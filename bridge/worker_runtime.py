"""Supervise worker threads without blindly replaying ambiguous external writes."""
import logging

LOG=logging.getLogger(__name__)


def run(stop, task, recover):
    while not stop.is_set():
        try:
            task()
            if stop.is_set():return
            LOG.error('worker returned unexpectedly: %s', task.__name__)
        except Exception:
            LOG.exception('worker interrupted: %s', task.__name__)
        # Recovery must succeed before another worker iteration can begin.
        while not stop.wait(1):
            try:
                recover()
                break
            except Exception:
                LOG.exception('worker recovery pending: %s', task.__name__)


def recover_kind(kind):
    import background as b
    import shadow
    with b.connect() as db:
        if kind=='generation':
            db.execute("UPDATE bg_jobs SET state='error',error='工作线程中断；未自动重试' WHERE state='running' AND kind!='compact'")
            db.execute("UPDATE bg_sends SET state='unconfirmed' WHERE state='sending'")
        elif kind=='work':
            db.execute("UPDATE work_items SET status='error',error='派发线程中断；请核查已有会话，未自动重试' WHERE status IN ('opening','launching','active')")
        elif kind=='artifacts':
            db.execute("UPDATE artifacts SET status='unconfirmed',error='创建线程中断；未自动重试' WHERE status='creating'")
            db.execute("UPDATE artifacts SET status='share_unconfirmed',error='发送线程中断；未自动重试' WHERE status='sharing'")
        db.commit()
        if kind in ('generation','inbox'):shadow.recover(db,restore_orphans=(kind=='inbox'))
