"""
Sequence model for Ledger application
"""
import threading
from contextlib import contextmanager
from django.db import models


_seq_local = threading.local()


class Sequence(models.Model):
    """
    Sequence model for generating robust, gap-less numbers.
    Used for Trip Numbers and Financial Record Entry Numbers.
    """
    key = models.CharField(max_length=100, unique=True)
    value = models.PositiveIntegerField(default=0)

    @classmethod
    def next_value(cls, key):
        """
        Atomically increment and return the next value for a given key.
        Uses a pre-reserved thread-local pool when inside `reserve_batch`.
        """
        batches = getattr(_seq_local, 'batches', None)
        if batches:
            pool = batches[-1].get(key)
            if pool and pool['next'] <= pool['end']:
                val = pool['next']
                pool['next'] += 1
                return val

        from django.db import transaction
        with transaction.atomic():
            seq, created = cls.objects.select_for_update().get_or_create(key=key)
            seq.value += 1
            seq.save()
            return seq.value

    @classmethod
    @contextmanager
    def reserve_batch(cls, counts_by_key):
        """
        Atomically reserve contiguous sequence ranges for all keys in `counts_by_key`
        up front so subsequent `next_value(key)` calls avoid per-row DB round-trips.
        """
        counts = {k: int(v) for k, v in counts_by_key.items() if v and v > 0}
        if not counts:
            yield
            return

        from django.db import transaction
        keys = sorted(counts.keys())
        pool = {}
        with transaction.atomic():
            existing = {
                s.key: s
                for s in cls.objects.select_for_update().filter(key__in=keys)
            }
            missing_keys = [k for k in keys if k not in existing]
            if missing_keys:
                cls.objects.bulk_create(
                    [cls(key=k, value=0) for k in missing_keys],
                    ignore_conflicts=True,
                )
                existing.update({
                    s.key: s
                    for s in cls.objects.select_for_update().filter(key__in=missing_keys)
                })

            to_update = []
            for k in keys:
                seq = existing[k]
                count = counts[k]
                start = seq.value + 1
                end = seq.value + count
                seq.value = end
                to_update.append(seq)
                pool[k] = {'next': start, 'end': end}
            cls.objects.bulk_update(to_update, ['value'])

        batches = getattr(_seq_local, 'batches', None)
        if batches is None:
            batches = []
            _seq_local.batches = batches
        batches.append(pool)
        try:
            yield
        finally:
            batches.pop()

    def __str__(self):
        return f"{self.key}: {self.value}"
