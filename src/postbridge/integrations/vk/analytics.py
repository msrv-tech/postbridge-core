import re

from postbridge.integrations.analytics import AnalyticsUnavailable, counts, observed, payload, require
from postbridge.integrations.vk.publisher import VK_API_BASE, VK_API_VERSION, _parse_group_id


def _read(client, token, method, **params):
    data = payload(client.post(f"{VK_API_BASE}/{method}", data={
        **params, "v": VK_API_VERSION, "access_token": token,
    }))
    if "error" in data:
        code = data["error"].get("error_code")
        if code in (5, 7, 15, 27):
            raise AnalyticsUnavailable("permission_required")
        if code in (6, 29):
            raise AnalyticsUnavailable("rate_limited")
        raise AnalyticsUnavailable("provider_rejected")
    return data.get("response", [])


def _wall_owner(client, token, channel):
    label = channel.strip().removeprefix("vk/")
    if re.fullmatch(r"-?[0-9]{1,20}", label):
        require(int(label) != 0, "post_not_accessible")
        return str(_parse_group_id(label))

    require(re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", label), "post_not_accessible")
    response = _read(client, token, "groups.getById", group_ids=label)
    if isinstance(response, dict):
        response = response.get("groups", [])
    require(isinstance(response, list), "invalid_response")
    require(len(response) == 1, "post_not_accessible")
    group_id = counts(response[0], {"id": "id"}).get("id", 0)
    require(group_id > 0, "invalid_response")
    return f"-{group_id}"


def read_many(client, credentials, ids, channel):
    require(credentials, "permission_required")
    token = credentials.user_access_token or credentials.access_token
    require(token, "permission_required")
    owner = _wall_owner(client, token, channel)
    refs = {value: f"{owner}_{value}" if value.isascii() and value.isdigit() else value for value in ids}
    refs = {value: ref for value, ref in refs.items() if re.fullmatch(re.escape(owner) + r"_[0-9]+", ref)}
    if not refs:
        return {}
    requested = set(refs.values())
    posts = _read(client, token, "wall.getById", posts=",".join(sorted(requested)))
    if isinstance(posts, dict):
        posts = posts.get("items", [])
    out = {}
    for post in posts:
        ref = f"{post.get('owner_id')}_{post.get('id')}"
        if ref in requested:
            out[ref] = observed(counts(
                {key: (post.get(key) or {}).get("count") for key in ("views", "likes", "comments", "reposts")},
                {key: key for key in ("views", "likes", "comments", "reposts")},
            ), url=f"https://vk.com/wall{ref}")
    return {value: out[ref] for value, ref in refs.items() if ref in out}
