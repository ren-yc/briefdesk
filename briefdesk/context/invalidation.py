"""删除或合并可能已提交时，保守作废所有关联缓存。"""

_cache_epoch = 0


def get_context_cache_epoch() -> int:
    return _cache_epoch


def bump_context_cache_epoch() -> int:
    global _cache_epoch
    _cache_epoch += 1
    return _cache_epoch
