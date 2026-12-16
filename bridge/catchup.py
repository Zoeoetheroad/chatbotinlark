"""Passive history repair. One worker, cursor and allowlisted chat per database."""
import json
import logging
import re
import time

import context_store as ctx
import group_config

LOG = logging.getLogger('catchup')
INTERVAL = 300
GRACE = 60  # give live events priority
WINDOW = 6 * 3600
OVERLAP = 30


def fetch(bridge, start, end, token):
    params = dict(container_id_type='chat', container_id=ctx.PILOT,
                  start_time=str(start), end_time=str(end), sort_type='ByCreateTimeAsc', page_size=50)
    if token:
        params['page_token'] = token
    raw = bridge.run([bridge.LARK, '--profile', bridge.PROFILE, 'api', 'GET',
                      '/open-apis/im/v1/messages', '--as', 'bot', '--params', json.dumps(params)])
    envelope = json.loads(raw)
    if envelope.get('ok') is False or envelope.get('code', 0) != 0:
        raise RuntimeError('history rejected')
    data = envelope['data']
    if data.get('code', 0) != 0:
        raise RuntimeError('history rejected')
    return data.get('data', data)


def repair(db, bridge, stop, now, read=fetch):
    chat = ctx.PILOT
    if group_config.DEPLOYED_CHATS.get(bridge.BASE) != chat:
        raise ValueError('history worker binding mismatch')
    enabled = db.execute('SELECT enabled_ms FROM context_settings WHERE chat=?', (chat,)).fetchone()[0]
    db.execute('CREATE TABLE IF NOT EXISTS history_cursor(chat TEXT PRIMARY KEY, through_sec INTEGER NOT NULL)')
    db.execute('INSERT OR IGNORE INTO history_cursor VALUES (?,?)', (chat, max(enabled//1000, now-600)))
    db.commit()
    cursor = db.execute('SELECT through_sec FROM history_cursor WHERE chat=?', (chat,)).fetchone()[0]
    total = 0
    while cursor < now-GRACE and not stop.is_set():
        start, end = max(enabled//1000, cursor-OVERLAP), min(cursor+WINDOW, now-GRACE)
        token, seen = None, set()
        while not stop.is_set():
            page = read(bridge, start, end, token)
            if not isinstance(page.get('items'), list) or type(page.get('has_more')) is not bool:
                raise ValueError('invalid history page')
            if stop.is_set():
                return total
            with db:
                for msg in page['items']:
                    sender = msg.get('sender') or {}
                    if (msg.get('chat_id') != chat or msg.get('deleted') or sender.get('sender_type') != 'user'
                            or not sender.get('id') or sender['id'] == bridge.BOT):
                        continue
                    mid = msg['message_id']
                    stamp = int(msg['create_time'])
                    if not re.fullmatch(r'om_[A-Za-z0-9_-]+', mid):
                        raise ValueError('invalid history id')
                    if not max(enabled, start*1000) <= stamp < end*1000:
                        continue
                    # A pending live delivery owns its ID. Never steal it or schedule a second action.
                    inserted = db.execute("INSERT OR IGNORE INTO inbox(id,event,state,updated) VALUES (?,'{}','archived',?)",
                                          (mid, time.time())).rowcount
                    if not inserted:
                        inserted=db.execute('''UPDATE inbox SET state='archived',event='{}',updated=?
                            WHERE id=? AND state='failed' AND (event='{}' OR json_extract(event,'$.chat_id')=?)''',
                            (time.time(),mid,chat)).rowcount
                    if inserted:
                        packed = dict(bridge.pack(msg), backfill=True)
                        total += db.execute('INSERT OR IGNORE INTO context_messages(chat,mid,payload) VALUES (?,?,?)',
                                            (chat,mid,json.dumps(packed,ensure_ascii=False))).rowcount
                if not page['has_more']:
                    db.execute('UPDATE history_cursor SET through_sec=max(through_sec,?) WHERE chat=?', (end,chat))
                    cursor = end
                    break
            token = page.get('page_token')
            if not token or token in seen:
                raise ValueError('history pagination stalled')
            seen.add(token)
            stop.wait(0.3)
    return total


def late_failures(db,bridge,now):
    # A live event can exhaust retries after pagination has already passed its timestamp.
    chat=ctx.PILOT
    if group_config.DEPLOYED_CHATS.get(bridge.BASE)!=chat:return
    enabled=db.execute('SELECT enabled_ms FROM context_settings WHERE chat=?',(chat,)).fetchone()[0]
    rows=db.execute('''SELECT id,json_extract(event,'$.sender_id') FROM inbox
        WHERE state='failed' AND updated BETWEEN ? AND ? AND json_extract(event,'$.chat_id')=?
        AND json_extract(event,'$.message_id')=id ORDER BY updated DESC LIMIT 8''',(now-86400,now,chat)).fetchall()
    for mid,person in rows:
        if not person or person==bridge.BOT or not re.fullmatch(r'om_[A-Za-z0-9_-]+',mid):continue
        try:
            msg=bridge.get_message(mid,chat)
            sender=msg.get('sender') or {}
            if (msg.get('chat_id')!=chat or msg.get('message_id')!=mid or msg.get('deleted')
                or sender.get('sender_type')!='user' or sender.get('id')!=person
                or not enabled<=int(msg['create_time'])<=now*1000):continue
            with db:
                if db.execute("UPDATE inbox SET state='archived',event='{}',updated=? WHERE id=? AND state='failed'",(now,mid)).rowcount:
                    db.execute('INSERT OR IGNORE INTO context_messages(chat,mid,payload) VALUES(?,?,?)',
                               (chat,mid,json.dumps(dict(bridge.pack(msg),backfill=True),ensure_ascii=False)))
        except Exception as exc:
            LOG.warning('passive recovery failed: %s',type(exc).__name__)


def run(bridge, stop):
    db = bridge.background.connect()
    try:
        due = previous = 0
        retry = 30
        while not stop.is_set():
            now = int(time.time())
            if now >= due or now-previous > 30 or now < previous:
                try:
                    count = repair(db, bridge, stop, now)
                    if not stop.is_set():
                        LOG.info('history checked through=%s added=%s', now-GRACE, count)
                    if not stop.is_set():
                        try:
                            import watch
                            watch.reconcile(db,bridge,now,fetch)
                            late_failures(db,bridge,now)
                        except Exception as exc:
                            db.rollback()
                            LOG.warning('receipt or recovery check failed: %s',type(exc).__name__)
                    due = now + INTERVAL
                    retry = 30
                except Exception as exc:
                    db.rollback()
                    LOG.warning('history retry in %ss error_type=%s', retry, type(exc).__name__)
                    due = int(time.time()) + retry
                    retry = min(INTERVAL, retry*2)
            previous = int(time.time())
            stop.wait(10)
    finally:
        db.close()
