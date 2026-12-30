"""Exercise real Redis + Celery on a UUID namespace, without production DB writes.

Run in a one-off application container with the deployment's env_file. Only
synthetic baskets are injected; task dispatch, worker, locks and Redis are real.
"""

import os
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import patch


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'cms.settings')

    import django
    from django.conf import settings
    from django.test import override_settings

    django.setup()

    from celery.contrib.testing.worker import start_worker
    from django.core.cache import cache

    from cms.celery import app
    from files.services import association_recommendations as ar

    namespace = 'ar-smoke-' + uuid.uuid4().hex + ':'
    cache_config = dict(settings.CACHES['default'], KEY_PREFIX=namespace)
    if cache_config['BACKEND'] != 'django_redis.cache.RedisCache':
        raise RuntimeError('This smoke test requires deployment Redis, isolated by KEY_PREFIX')

    app.conf.task_always_eager = False
    app.conf.task_ignore_result = True
    app.conf.broker_transport_options = {'global_keyprefix': namespace, 'visibility_timeout': 60}

    with override_settings(CACHES={'default': cache_config}, RECOMMENDATION_STRATEGY='association', ASSOCIATION_MIN_USERS=2, ASSOCIATION_MIN_CONFIDENCE=0.5):
        redis_client = cache.client.get_client(write=True)
        try:
            with patch.object(ar, 'build_transactions', return_value=[{1, 2, 3}, {1, 2, 3}, {1, 2}, {4}, {4}]) as baskets:
                with start_worker(app, pool='solo', concurrency=1, queues=['long_tasks'], perform_ping_check=False, shutdown_timeout=15, loglevel='ERROR'):
                    ar.ensure_rules_build()
                    ar.ensure_rules_build()
                    deadline = time.monotonic() + 15
                    while cache.get(ar.CACHE_KEY) is None and time.monotonic() < deadline:
                        time.sleep(0.1)
                    snapshot = cache.get(ar.CACHE_KEY)
                    assert snapshot and ((1, 2), 3, 2 / 3, 2) in snapshot
                    assert baskets.call_count == 1, baskets.call_count
            lock = cache.lock(ar.BUILD_LOCK, timeout=60)
            assert lock.acquire(blocking=False)
            try:
                with patch.object(ar, 'build_transactions', side_effect=AssertionError('duplicate mining')):
                    assert ar.build_and_cache_rules() is None
            finally:
                lock.release()
            with patch.object(ar, 'build_transactions', side_effect=RuntimeError('injected build failure')):
                try:
                    ar.build_and_cache_rules()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError('expected failure')
            assert cache.get(ar.CACHE_KEY) == snapshot
            assert not redis_client.exists(cache.make_key(ar.BUILD_LOCK))
            print('PASS: real Redis broker -> long_tasks worker -> FP-Growth -> atomic snapshot; dedup, Redis lock and failure retention')
        finally:
            # Exact UUID-owned namespace only; never FLUSHDB/FLUSHALL or CF keys.
            keys = list(redis_client.scan_iter(match=namespace + '*'))
            if keys:
                redis_client.delete(*keys)


if __name__ == '__main__':
    main()
