"""X（Twitter）公开时间线客户端。

只使用 X 网页端自身使用的匿名访客令牌与 GraphQL 接口：

- ``POST /1.1/guest/activate.json`` 获取 guest token；
- ``GET /graphql/<queryId>/UserOriginalsTimeline`` 读取某个用户的最新原创帖；
- ``GET /graphql/<queryId>/TweetDetail`` 读取一条帖子的详情和回复。

新版 x-web 的 queryId 会随 X 前端部署轮换，因此这里会在请求返回
“Query not found” 时从 x.com 当前页面引用的 JS 文件中重新提取 queryId。
不需要登录 Cookie。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import asyncio
import html
import json
import logging
import re
import time

import httpx

#: X 网页端公开使用的 Bearer Token（与 x.com 前端打包在同一个包里）。
WEB_BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

GUEST_ACTIVATE_URL = "https://api.x.com/1.1/guest/activate.json"
GRAPHQL_BASE = "https://api.x.com/graphql"
WEB_PROFILE_URL = "https://x.com/{screen_name}"
WEB_STATUS_URL = "https://x.com/{screen_name}/status/{tweet_id}"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)

TIMELINE_OPERATION = "UserOriginalsTimeline"
TWEET_DETAIL_OPERATION = "TweetDetail"

#: 当前已知可用的 queryId。请求失败时会自动重新发现，不需要手工修改。
DEFAULT_QUERY_IDS: Dict[str, str] = {
    TIMELINE_OPERATION: "aU7x1A4h5OHsus85-Hjv_w",
    TWEET_DETAIL_OPERATION: "EPqEz6z4WlUBptr1zuatYA",
}

#: 新版 x-web 查询中由 Relay 提供的功能开关。未知开关默认填 False。
RELAY_FLAGS: Dict[str, bool] = {
    "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentssupplementaryframeenabledrelayprovider": False,
    "__relay_internal__pv__replydownvoteenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetcomponentsgrokanalyzepostrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestranslationgroktranslatedpostenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestranslationnoteautotranslationenabledrelayprovider": True,
    "__relay_internal__pv__brandpartnerlabelenabledrelayprovider": False,
    "__relay_internal__pv__brandpartnerreviewenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentsmediavideochaptersfetchenabledrelayprovider": False,
    "__relay_internal__pv__composerv2enabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetliveeventpostcontextliveeventpostcontextenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetsportspostcontextenabledrelayprovider": True,
    "__relay_internal__pv__timelineuserbioautotranslationrelayprovider": True,
}

#: UserOriginalsTimeline 的普通变量。其余变量由 query 定义决定。
TIMELINE_BASE_VARIABLES: Dict[str, Any] = {
    "screenName": "",
    "count": 20,
    "cursor": None,
    "sortByMostLiked": None,
}

#: TweetDetail 的普通变量。其余变量由 query 定义决定。
TWEET_DETAIL_BASE_VARIABLES: Dict[str, Any] = {
    "cursor": None,
    "focalTweetId": "",
    "rankingMode": None,
    "referrer": None,
    "ruxContext": None,
    "withFocalTweet": True,
    "withRuxInjections": None,
}

#: 没有成功从 JS 中解析出变量列表时使用的兜底列表。
TIMELINE_FALLBACK_VARIABLES: List[str] = [
    "screenName",
    "count",
    "cursor",
    "sortByMostLiked",
    *RELAY_FLAGS.keys(),
]
TWEET_DETAIL_FALLBACK_VARIABLES: List[str] = [
    *TWEET_DETAIL_BASE_VARIABLES.keys(),
    *RELAY_FLAGS.keys(),
]

_SCRIPT_URL_RE = re.compile(
    r"https://abs\.twimg\.com/(?:x-web|responsive-web)/[^\"'\\\s<>]+?\.js"
)
#: 新版 x-web Relay 打包格式：params:{id:`...`,metadata:{},name:`...`}
_RELAY_OPERATION_RE = re.compile(
    r"params:\{id:[`\"]([^`\"]+)[`\"],metadata:\{\},name:[`\"]([^`\"]+)[`\"]"
)
#: 旧版 responsive-web 打包格式：queryId:"...",operationName:"..."
_LEGACY_OPERATION_RE = re.compile(
    r"queryId:[`\"]([^`\"]+)[`\"].{0,300}?operationName:[`\"]([^`\"]+)[`\"]"
)

_MIN_GUEST_TOKEN_TTL = 3000.0
_PLUGIN_LOGGER_NAME = "plugin.github.Hug-Yo.xpost-monitor"


class XClientError(RuntimeError):
    """X 接口调用失败。"""


class XRateLimitError(XClientError):
    """X 接口返回限流。"""


@dataclass(frozen=True)
class XMedia:
    """推文中的媒体。

    Attributes:
        url: 可直接下载的媒体地址。
        kind: ``photo`` / ``video`` / ``animated_gif``。
    """

    url: str
    kind: str


@dataclass(frozen=True)
class XPost:
    """一条解析后的 X 帖子。"""

    id: str
    screen_name: str
    author_name: str
    text: str
    created_at: datetime
    url: str
    media: List[XMedia]
    mentions: Tuple[str, ...] = ()
    like_count: int = 0
    reply_count: int = 0
    retweet_count: int = 0
    view_count: int = 0
    bookmark_count: int = 0
    quote_count: int = 0
    author_avatar_url: str = ""
    author_verified_type: str = ""


@dataclass(frozen=True)
class XProfile:
    """X 用户资料，用于 AI 锐评上下文。"""

    screen_name: str
    name: str
    bio: str
    location: str = ""
    followers: int = 0
    following: int = 0
    profile_url: str = ""
    avatar_url: str = ""
    verified_type: str = ""


@dataclass
class _OperationSpec:
    """某个 GraphQL operation 的当前 queryId 与变量列表。"""

    query_id: str
    variable_names: List[str]


def _as_int(value: Any) -> int:
    """把 X 返回的数字字段安全地转成 int。"""

    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _first_dict(container: Any, *keys: str) -> Dict[str, Any]:
    """按顺序从嵌套字典里取值，并保证返回字典。"""

    current = container
    for key in keys:
        if not isinstance(current, dict):
            return {}
        current = current.get(key)
    return current if isinstance(current, dict) else {}


def _tweet_text(tweet: Dict[str, Any]) -> str:
    """读取新版/旧版推文结构中的正文。"""

    details = _first_dict(tweet, "details")
    legacy = _first_dict(tweet, "legacy")
    text = details.get("full_text") or legacy.get("full_text") or ""
    if not text:
        extended = _first_dict(legacy, "extended_tweet")
        text = extended.get("full_text") or ""
    return html.unescape(str(text))


def _tweet_created_at(tweet: Dict[str, Any]) -> datetime:
    """读取推文发布时间，失败时退回当前时间。"""

    created_at_ms = _first_dict(tweet, "details").get("created_at_ms")
    if created_at_ms is not None:
        try:
            return datetime.fromtimestamp(int(created_at_ms) / 1000, tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            pass

    raw = _first_dict(tweet, "legacy").get("created_at")
    if isinstance(raw, str) and raw:
        try:
            return datetime.strptime(raw, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.now(tz=timezone.utc)


def _tweet_media(tweet: Dict[str, Any]) -> List[XMedia]:
    """提取推文中的图片/视频实体。"""

    media: List[XMedia] = []
    for item in tweet.get("media_entities2") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("media_url_https") or "").strip()
        kind = str(item.get("type") or "").strip().lower()
        if not url or kind not in {"photo", "video", "animated_gif"}:
            continue
        status = _first_dict(item, "ext_media_availability").get("status")
        if status and status != "Available":
            continue
        media.append(XMedia(url=url, kind=kind))
    return media


def _author_avatar_url(author: Dict[str, Any]) -> str:
    """提取作者头像地址，并优先替换为更清晰的 _bigger 规格。"""

    raw = str(
        _first_dict(author, "avatar").get("image_url")
        or _first_dict(author, "legacy").get("profile_image_url_https")
        or ""
    ).strip()
    if not raw:
        return ""
    return re.sub(r"_normal(\.[a-zA-Z0-9]+)$", r"_bigger\1", raw)


def _author_verified_type(author: Dict[str, Any]) -> str:
    """提取作者认证徽章类型：blue / business / government / 空字符串。"""

    verification = _first_dict(author, "verification")
    legacy = _first_dict(author, "legacy")
    vtype = str(verification.get("verified_type") or legacy.get("verified_type") or "").strip().lower()
    if vtype == "business":
        return "business"
    if vtype == "government":
        return "government"
    is_blue = bool(author.get("is_blue_verified") or verification.get("is_blue_verified"))
    is_verified = bool(verification.get("verified") or legacy.get("verified"))
    if is_blue or is_verified:
        return "blue"
    return ""


def _parse_tweet(tweet: Dict[str, Any], fallback_screen_name: str) -> Optional[XPost]:
    """把一条 TimelineTweet 结果转换成 XPost。"""

    if not isinstance(tweet, dict):
        return None

    # 某些推文会包一层 TweetWithVisibilityResults。
    if tweet.get("__typename") == "TweetWithVisibilityResults":
        nested = tweet.get("tweet")
        if isinstance(nested, dict):
            tweet = nested

    tweet_id = str(tweet.get("rest_id") or "").strip()
    if not tweet_id:
        return None

    author = _first_dict(tweet, "core", "user_results", "result")
    author_core = _first_dict(author, "core")
    screen_name = str(author_core.get("screen_name") or fallback_screen_name).strip()
    author_name = str(author_core.get("name") or screen_name).strip()
    counts = _first_dict(tweet, "counts")
    legacy = _first_dict(tweet, "legacy")
    views = _first_dict(tweet, "views")
    mention_entities = tweet.get("mention_entities") or []
    mentions = tuple(
        str(item.get("screen_name") or "").strip().lower()
        for item in mention_entities
        if isinstance(item, dict) and str(item.get("screen_name") or "").strip()
    )

    return XPost(
        id=tweet_id,
        screen_name=screen_name,
        author_name=author_name,
        text=_tweet_text(tweet),
        created_at=_tweet_created_at(tweet),
        url=f"https://x.com/{screen_name}/status/{tweet_id}",
        media=_tweet_media(tweet),
        mentions=mentions,
        like_count=_as_int(counts.get("favorite_count") or legacy.get("favorite_count")),
        reply_count=_as_int(counts.get("reply_count") or legacy.get("reply_count")),
        retweet_count=_as_int(counts.get("retweet_count") or legacy.get("retweet_count")),
        view_count=_as_int(views.get("count")),
        bookmark_count=_as_int(counts.get("bookmark_count") or legacy.get("bookmark_count")),
        quote_count=_as_int(counts.get("quote_count") or legacy.get("quote_count")),
        author_avatar_url=_author_avatar_url(author),
        author_verified_type=_author_verified_type(author),
    )


def _extract_operation_from_js(js_text: str, operation_name: str) -> Optional[_OperationSpec]:
    """从一份 JS 文本中提取指定 operation 的 queryId 和变量名。"""

    match = None
    for candidate in _RELAY_OPERATION_RE.finditer(js_text):
        if candidate.group(2) == operation_name:
            match = candidate
            break
    if match is None:
        for candidate in _LEGACY_OPERATION_RE.finditer(js_text):
            if candidate.group(2) == operation_name:
                match = candidate
                break
    if match is None:
        return None

    variable_names: List[str] = []
    prefix = js_text[: match.start()]
    operation_start = prefix.rfind("operation:{argumentDefinitions:[")
    if operation_start != -1:
        operation_end = js_text.find("],kind:`Operation`", operation_start)
        if operation_end == -1:
            operation_end = js_text.find("],kind:\"Operation\"", operation_start)
        if operation_end != -1:
            block = js_text[operation_start:operation_end]
            variable_names = re.findall(r"name:[`\"]([^`\"]+)[`\"]", block)

    if not variable_names:
        variable_names = list(
            TIMELINE_FALLBACK_VARIABLES
            if operation_name == TIMELINE_OPERATION
            else TWEET_DETAIL_FALLBACK_VARIABLES
        )
    return _OperationSpec(query_id=match.group(1), variable_names=variable_names)


class XClient:
    """访问 X 公开时间线的异步客户端。"""

    def __init__(
        self,
        *,
        proxy_url: str,
        timeout: float,
        data_dir: Path,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.proxy_url = proxy_url.strip()
        self.timeout = timeout
        self.data_dir = data_dir
        self.logger = logger or logging.getLogger(_PLUGIN_LOGGER_NAME)
        self._http: Optional[httpx.AsyncClient] = None
        self._guest_token = ""
        self._guest_token_at = 0.0
        self._specs: Dict[str, _OperationSpec] = {
            name: _OperationSpec(
                query_id=query_id,
                variable_names=list(
                    TIMELINE_FALLBACK_VARIABLES
                    if name == TIMELINE_OPERATION
                    else TWEET_DETAIL_FALLBACK_VARIABLES
                ),
            )
            for name, query_id in DEFAULT_QUERY_IDS.items()
        }
        self._cache_path = self.data_dir / "x_query_ids.json"
        self._load_query_cache()

    # ── HTTP 与缓存 ──

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                proxy=self.proxy_url or None,
                timeout=httpx.Timeout(self.timeout),
                follow_redirects=True,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": "https://x.com/",
                    "Origin": "https://x.com",
                    "Content-Type": "application/json",
                },
            )
        return self._http

    async def close(self) -> None:
        client, self._http = self._http, None
        if client is not None and not client.is_closed:
            await client.aclose()

    def _load_query_cache(self) -> None:
        try:
            raw = self._cache_path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except FileNotFoundError:
            return
        except Exception as exc:  # 缓存损坏时不影响插件启动
            self.logger.warning("读取 X queryId 缓存失败：%s", exc)
            return

        operations = payload.get("operations") if isinstance(payload, dict) else None
        if not isinstance(operations, dict):
            return
        for name, item in operations.items():
            if not isinstance(item, dict):
                continue
            query_id = str(item.get("query_id") or "").strip()
            variable_names = item.get("variable_names")
            if not query_id or not isinstance(variable_names, list):
                continue
            self._specs[name] = _OperationSpec(
                query_id=query_id,
                variable_names=[str(value) for value in variable_names if value],
            )

    async def _save_query_cache(self) -> None:
        payload = {
            "updated_at": int(time.time()),
            "operations": {
                name: {
                    "query_id": spec.query_id,
                    "variable_names": spec.variable_names,
                }
                for name, spec in self._specs.items()
            },
        }
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(
                self._cache_path.write_text,
                json.dumps(payload, ensure_ascii=False, indent=2),
                "utf-8",
            )
        except Exception as exc:
            self.logger.warning("写入 X queryId 缓存失败：%s", exc)

    # ── 访客令牌 ──

    async def _ensure_guest_token(self, *, force: bool = False) -> str:
        now = time.monotonic()
        if not force and self._guest_token and now - self._guest_token_at < _MIN_GUEST_TOKEN_TTL:
            return self._guest_token

        client = await self._get_http()
        response = await client.post(
            GUEST_ACTIVATE_URL,
            headers={"Authorization": f"Bearer {WEB_BEARER_TOKEN}"},
        )
        if response.status_code == 429:
            raise XRateLimitError("X 访客令牌申请被限流（HTTP 429）")
        if response.status_code >= 400:
            raise XClientError(f"X 访客令牌申请失败：HTTP {response.status_code} {response.text[:200]}")
        try:
            token = str(response.json().get("guest_token") or "").strip()
        except ValueError as exc:
            raise XClientError("X 访客令牌响应不是合法 JSON") from exc
        if not token:
            raise XClientError("X 访客令牌响应缺少 guest_token")
        self._guest_token = token
        self._guest_token_at = now
        return token

    # ── 时间线与帖子详情 ──

    async def fetch_timeline(self, screen_name: str, *, count: int = 20) -> List[XPost]:
        """读取指定用户的最新原创帖，按发布时间从新到旧排序。"""

        _, posts = await self.fetch_timeline_with_profile(screen_name, count=count)
        return posts

    async def fetch_timeline_with_profile(
        self, screen_name: str, *, count: int = 20
    ) -> Tuple[XProfile, List[XPost]]:
        """同时读取用户资料和最新原创帖，供 AI 锐评使用。"""

        screen_name = screen_name.lstrip("@").strip()
        if not screen_name:
            raise XClientError("screen_name 不能为空")

        payload = await self._fetch_operation(
            TIMELINE_OPERATION,
            page_url=WEB_PROFILE_URL.format(screen_name=screen_name),
            base_variables=TIMELINE_BASE_VARIABLES,
            overrides={"screenName": screen_name, "count": count},
        )
        posts = self._parse_timeline(payload, screen_name)
        profile = self._parse_profile(payload, screen_name)
        return profile, posts

    async def fetch_post(self, tweet_id: str, *, screen_name: str = "") -> Optional[XPost]:
        """读取单条帖子（包含主帖本身，不读取回复）。"""

        tweet_id = str(tweet_id).strip()
        if not tweet_id:
            raise XClientError("tweet_id 不能为空")
        screen_name = screen_name.lstrip("@").strip() or "i"
        payload = await self._fetch_operation(
            TWEET_DETAIL_OPERATION,
            page_url=WEB_STATUS_URL.format(screen_name=screen_name, tweet_id=tweet_id),
            base_variables=TWEET_DETAIL_BASE_VARIABLES,
            overrides={"focalTweetId": tweet_id},
        )
        result = _first_dict(payload, "data", "tweet_result_by_rest_id", "result")
        post = _parse_tweet(result, screen_name) if result else None
        if post is not None:
            return post

        # 少数响应只在会话时间线里包含主帖。
        conversation = _first_dict(payload, "data", "threaded_conversation_with_injections_v2")
        instructions = conversation.get("instructions") if isinstance(conversation, dict) else None
        for result in self._iter_timeline_tweet_results(instructions):
            candidate = _parse_tweet(result, screen_name)
            if candidate is not None and candidate.id == tweet_id:
                return candidate
        return None

    async def fetch_replies(
        self, tweet_id: str, *, screen_name: str = "", limit: int = 5
    ) -> List[XPost]:
        """读取一条帖子下的回复，按 X 返回的顺序最多返回 ``limit`` 条。"""

        tweet_id = str(tweet_id).strip()
        if not tweet_id:
            raise XClientError("tweet_id 不能为空")
        if limit <= 0:
            return []
        screen_name = screen_name.lstrip("@").strip() or "i"
        payload = await self._fetch_operation(
            TWEET_DETAIL_OPERATION,
            page_url=WEB_STATUS_URL.format(screen_name=screen_name, tweet_id=tweet_id),
            base_variables=TWEET_DETAIL_BASE_VARIABLES,
            overrides={"focalTweetId": tweet_id},
        )
        return self._parse_replies(payload, tweet_id, screen_name, limit)

    async def _fetch_operation(
        self,
        operation_name: str,
        *,
        page_url: str,
        base_variables: Dict[str, Any],
        overrides: Dict[str, Any],
    ) -> Dict[str, Any]:
        """发送 GraphQL 查询，并在 queryId / 访客令牌失效时自动刷新重试。"""

        spec = self._specs.get(operation_name)
        if spec is None:
            default_variables = (
                TIMELINE_FALLBACK_VARIABLES
                if operation_name == TIMELINE_OPERATION
                else TWEET_DETAIL_FALLBACK_VARIABLES
            )
            spec = _OperationSpec(
                query_id=DEFAULT_QUERY_IDS[operation_name],
                variable_names=list(default_variables),
            )
            self._specs[operation_name] = spec

        force_guest = False
        force_query = False
        for _ in range(8):
            guest_token = await self._ensure_guest_token(force=force_guest)
            variables = self._build_variables(base_variables, overrides, spec)
            response = await self._request_operation(operation_name, spec.query_id, variables, guest_token)

            if response.status_code == 200:
                payload = self._safe_json(response)
                if not payload:
                    raise XClientError(f"X {operation_name} 响应不是合法 JSON")
                return payload

            if response.status_code == 404:
                if force_query:
                    raise XClientError(f"X {operation_name} queryId 无效，且自动刷新后仍失败")
                await self._refresh_operation(page_url, operation_name)
                spec = self._specs[operation_name]
                force_query = True
                continue

            if response.status_code == 403:
                if force_guest:
                    raise XClientError("X 拒绝了访客令牌（HTTP 403）")
                force_guest = True
                continue

            if response.status_code == 429:
                raise XRateLimitError(f"X {operation_name} 接口被限流（HTTP 429）")

            if response.status_code == 422:
                payload = self._safe_json(response)
                missing = self._missing_variable(payload)
                if missing and missing not in spec.variable_names:
                    spec.variable_names.append(missing)
                    await self._save_query_cache()
                    continue
                if "query" in response.text.lower() and not force_query:
                    await self._refresh_operation(page_url, operation_name)
                    spec = self._specs[operation_name]
                    force_query = True
                    continue
                raise XClientError(
                    f"X {operation_name} 请求参数错误：HTTP 422 {response.text[:300]}"
                )

            raise XClientError(
                f"X {operation_name} 请求失败：HTTP {response.status_code} {response.text[:200]}"
            )

        raise XClientError(f"X {operation_name} 请求重试次数过多")

    @staticmethod
    def _safe_json(response: httpx.Response) -> Dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _missing_variable(payload: Dict[str, Any]) -> str:
        """从 GraphQL 422 错误中取出缺失的变量名。"""

        for error in payload.get("errors") or []:
            if not isinstance(error, dict):
                continue
            path = error.get("path")
            if isinstance(path, list) and len(path) >= 2 and path[0] == "variable":
                return str(path[1])
        return ""

    @staticmethod
    def _build_variables(
        base_variables: Dict[str, Any],
        overrides: Dict[str, Any],
        spec: _OperationSpec,
    ) -> Dict[str, Any]:
        variables: Dict[str, Any] = dict(base_variables)
        variables.update(RELAY_FLAGS)
        variables.update(overrides)
        for name in spec.variable_names:
            if name not in variables:
                variables[name] = False
        return variables

    async def _request_operation(
        self, operation_name: str, query_id: str, variables: Dict[str, Any], guest_token: str
    ) -> httpx.Response:
        client = await self._get_http()
        return await client.get(
            f"{GRAPHQL_BASE}/{query_id}/{operation_name}",
            params={"variables": json.dumps(variables, ensure_ascii=False, separators=(",", ":"))},
            headers={
                "Authorization": f"Bearer {WEB_BEARER_TOKEN}",
                "x-guest-token": guest_token,
                "x-twitter-active-user": "yes",
                "x-twitter-client-language": "en",
            },
        )

    @staticmethod
    def _iter_timeline_tweet_results(instructions: Any) -> Iterator[Dict[str, Any]]:
        """从 timeline instructions 中按顺序取出推文结果。"""

        if not isinstance(instructions, list):
            return
        for instruction in instructions:
            if not isinstance(instruction, dict):
                continue
            entries = instruction.get("entries")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                content = entry.get("content")
                if not isinstance(content, dict):
                    continue
                items = content.get("items")
                if isinstance(items, list):
                    # TimelineTimelineModule 会把多条推文放在 items 里。
                    item_contents = [
                        item.get("item", {}).get("itemContent")
                        for item in items
                        if isinstance(item, dict)
                    ]
                else:
                    item_contents = [content.get("itemContent")]
                for item_content in item_contents:
                    if not isinstance(item_content, dict):
                        continue
                    tweet_results = item_content.get("tweet_results")
                    if not isinstance(tweet_results, dict):
                        continue
                    result = tweet_results.get("result")
                    if isinstance(result, dict):
                        yield result

    def _parse_profile(self, payload: Dict[str, Any], fallback_screen_name: str) -> XProfile:
        """从时间线响应中提取用户资料。

        新版 x-web 时间线顶层用户对象只带时间线，没有 ``core`` / ``profile_bio``；
        因此资料为空时回退到时间线首条帖子的作者对象。
        """

        user_result = _first_dict(payload, "data", "user_result_by_screen_name", "result")
        core = _first_dict(user_result, "core")
        bio = str(_first_dict(user_result, "profile_bio").get("description") or "").strip()
        location = str(_first_dict(user_result, "location").get("location") or "").strip()
        relationship = _first_dict(user_result, "relationship_counts")

        profile_source = user_result
        if not bio:
            timeline = _first_dict(user_result, "profile_user_originals_timeline", "timeline")
            instructions = timeline.get("instructions") if isinstance(timeline, dict) else None
            for result in self._iter_timeline_tweet_results(instructions):
                tweet = result
                if tweet.get("__typename") == "TweetWithVisibilityResults":
                    nested = tweet.get("tweet")
                    if isinstance(nested, dict):
                        tweet = nested
                author = _first_dict(tweet, "core", "user_results", "result")
                author_core = _first_dict(author, "core")
                author_screen_name = str(author_core.get("screen_name") or "").strip()
                if not author_core or (
                    author_screen_name and author_screen_name.lower() != fallback_screen_name.lower()
                ):
                    continue
                profile_source = author
                core = author_core
                bio = str(_first_dict(author, "profile_bio").get("description") or "").strip()
                location = str(_first_dict(author, "location").get("location") or "").strip()
                relationship = _first_dict(author, "relationship_counts")
                break

        screen_name = str(core.get("screen_name") or fallback_screen_name).strip() or fallback_screen_name
        name = str(core.get("name") or screen_name).strip() or screen_name
        return XProfile(
            screen_name=screen_name,
            name=name,
            bio=bio,
            location=location,
            followers=_as_int(relationship.get("followers")),
            following=_as_int(relationship.get("following")),
            profile_url=f"https://x.com/{screen_name}",
            avatar_url=_author_avatar_url(profile_source),
            verified_type=_author_verified_type(profile_source),
        )

    def _parse_timeline(self, payload: Dict[str, Any], fallback_screen_name: str) -> List[XPost]:
        user_result = _first_dict(payload, "data", "user_result_by_screen_name", "result")
        if not user_result:
            errors = payload.get("errors") if isinstance(payload, dict) else None
            raise XClientError(f"X 时间线响应缺少用户数据：{errors or payload}")

        timeline = _first_dict(user_result, "profile_user_originals_timeline", "timeline")
        instructions = timeline.get("instructions") if isinstance(timeline, dict) else None
        if not isinstance(instructions, list):
            raise XClientError("X 时间线响应缺少 instructions")

        posts: List[XPost] = []
        seen: set[str] = set()
        for result in self._iter_timeline_tweet_results(instructions):
            post = _parse_tweet(result, fallback_screen_name)
            if post is not None and post.id not in seen:
                seen.add(post.id)
                posts.append(post)

        posts.sort(key=lambda post: int(post.id), reverse=True)
        return posts

    def _parse_replies(
        self,
        payload: Dict[str, Any],
        focal_tweet_id: str,
        fallback_screen_name: str,
        limit: int,
    ) -> List[XPost]:
        data = payload.get("data")
        if not isinstance(data, dict):
            errors = payload.get("errors") if isinstance(payload, dict) else None
            raise XClientError(f"X 帖子详情响应缺少 data：{errors or payload}")

        conversation = _first_dict(data, "threaded_conversation_with_injections_v2")
        instructions = conversation.get("instructions") if isinstance(conversation, dict) else None
        if not isinstance(instructions, list):
            return []

        replies: List[XPost] = []
        seen: set[str] = set()
        for result in self._iter_timeline_tweet_results(instructions):
            post = _parse_tweet(result, fallback_screen_name)
            if post is None or post.id == focal_tweet_id or post.id in seen:
                continue
            seen.add(post.id)
            replies.append(post)
            if len(replies) >= limit:
                break
        return replies

    # ── queryId 自动刷新 ──

    async def _refresh_operation(self, page_url: str, operation_name: str) -> None:
        self.logger.info("X %s queryId 可能已轮换，正在从 x.com 前端重新提取", operation_name)
        spec = await self._discover_operation(page_url, operation_name)
        if spec is None:
            raise XClientError(f"未能从 x.com 当前前端 JS 中提取到 {operation_name} 的 queryId")
        self._specs[operation_name] = spec
        await self._save_query_cache()
        self.logger.info("已更新 X %s queryId：%s", operation_name, spec.query_id)

    async def _discover_operation(self, page_url: str, operation_name: str) -> Optional[_OperationSpec]:
        client = await self._get_http()
        page = await client.get(page_url)
        if page.status_code >= 400:
            raise XClientError(f"读取 x.com 前端页面失败：HTTP {page.status_code}")
        script_urls = list(dict.fromkeys(_SCRIPT_URL_RE.findall(page.text)))
        if not script_urls:
            raise XClientError("x.com 前端页面中没有找到 JS 资源")

        semaphore = asyncio.Semaphore(8)

        async def fetch_script(url: str) -> str:
            async with semaphore:
                try:
                    response = await client.get(url)
                except httpx.HTTPError as exc:
                    self.logger.debug("下载 X 前端 JS 失败：%s (%s)", url, exc)
                    return ""
                if response.status_code != 200:
                    return ""
                return response.text

        texts = await asyncio.gather(*(fetch_script(url) for url in script_urls))
        for text in texts:
            if operation_name not in text:
                continue
            spec = _extract_operation_from_js(text, operation_name)
            if spec is not None:
                return spec
        return None

    # ── 媒体下载 ──

    async def download_media(self, media: XMedia, *, max_bytes: int = 8 * 1024 * 1024) -> Optional[bytes]:
        """下载媒体图片或视频封面字节；超过大小限制或失败时返回 None。"""

        if media.kind not in {"photo", "video", "animated_gif"}:
            return None
        url = media.url
        if media.kind == "photo" and "name=" not in url:
            url = f"{url}{'&' if '?' in url else '?'}name=medium"
        return await self.download_image_url(url, max_bytes=max_bytes)

    async def download_image_url(self, url: str, *, max_bytes: int = 2 * 1024 * 1024) -> Optional[bytes]:
        """下载任意图片地址（用于头像或帖子媒体）的原始字节。"""

        url = str(url or "").strip()
        if not url:
            return None
        client = await self._get_http()
        try:
            response = await client.get(url)
        except httpx.HTTPError as exc:
            self.logger.warning("下载 X 图片失败：%s (%s)", url, exc)
            return None
        if response.status_code >= 400:
            self.logger.warning("下载 X 图片失败：HTTP %s %s", response.status_code, url)
            return None
        content_type = response.headers.get("content-type", "")
        if content_type and not content_type.startswith("image/"):
            self.logger.warning("X 媒体响应不是图片：%s (%s)", url, content_type)
            return None
        if len(response.content) > max_bytes:
            self.logger.warning("X 图片过大，已跳过：%s (%d 字节)", url, len(response.content))
            return None
        return response.content
