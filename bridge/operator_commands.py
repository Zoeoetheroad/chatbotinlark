"""Explicit, current-turn owner instructions from the authenticated local console."""
import re


def _clause_authorizes_send(clause):
    if not clause.strip():return False
    if re.search(r'如果|假如|比如|例如|等我|等会|稍后|以后|明天|下次|说过|他说|她说|对方说|有人说|拟稿|草稿|先写|先帮我写|怎么发|能否|能不能|是否|什么意思|怎么理解|[?？]|(?:吗|么)\s*[。！!]?$',clause):return False
    if re.search(r'(?:不要|不用|不能|不许|不准|不可|不必|别|先不|暂不|还不|没让|不想).{0,8}(?:发|回|说)',clause):return False
    return bool(re.search(r'(?:发|发送|发到|发回|转发到|转发回|贴到|回到|回|回复到)(?:一条|一句|一下|一段|条消息|消息|这个|这条|刚才那条)?(?:到|回|给)?(?:本群|群里|群中|这个群)',clause)
                or re.search(r'(?:在|到|给)(?:本群|群里|群中|这个群).{0,8}(?:发|发送|回复|回一句|回一条|说一句)',clause)
                or re.search(r'(?:直接发|直接发送|发出去|发过去|补发|照这个发|按这个发|就这么发|就发这个|现在发)(?:吧|呀|啊|就行|得了|一下|了)?',clause)
                or re.match(r'^\s*(?:发吧|发呀|发一下|发一下吧|发了|发了吧)\s*[！!。、,.~～]*$',clause))


def has_send_veto(text):
    if not isinstance(text,str):return False
    cleaned_full=re.sub(r'“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"|`[^`]*`','',text)
    if re.search(r'先等|等等|先留|先放|暂缓|暂停|等.{0,12}(?:再发|确认)|确认后|审核后|批准后|通过后|还没发|没发出|没发到|已(?:经)?.{0,5}发|发(?:到)?群里了|刚才.{0,8}发.{0,4}了|要不要|你觉得|还是先|要不然|能不能|是否|拟稿|草稿|如果|假如|比如|例如|他说|她说|等我|稍后|下次|以后.{0,3}发|明天|(?:发|回)[^。！？?!：:]{0,24}(?:[?？]|吗|么)|^发了[。！!]*$',cleaned_full):
        return True
    return bool(re.search(r'(?:不要|不用|不能|不许|不准|不可|不必|别|先不|暂不|还不|没让|不想).{0,8}(?:真的|实际)?(?:发|发送|回|说)',cleaned_full))


def authorizes_group_send(text):
    if not isinstance(text,str):return False
    cleaned_full=re.sub(r'“[^”]*”|「[^」]*」|‘[^’]*’|"[^"]*"|`[^`]*`','',text)
    # Global vetoes, conditionals, draft-only requests, or reported speech anywhere in the turn always block sending.
    if has_send_veto(cleaned_full):return False
    if re.search(r'拟稿|草稿|先写|先帮我写|如果|假如|比如|例如|等我|等会|稍后|明天|下次|说过|他说|她说|对方说|有人说',cleaned_full):return False
    command=re.split(r'[：:\n]',cleaned_full,1)[0]
    if _clause_authorizes_send(command):return True
    clauses=[c.strip() for c in re.split(r'[。！!?？，,]+',command) if c.strip()]
    if len(clauses)<=1:return False
    return any(_clause_authorizes_send(c) for c in clauses)


def authorized(job,payload):
    if job['kind']!='operator' or payload.get('send_policy')!=1 or payload.get('can_send') is not True:
        return False
    text=payload.get('text')
    if payload.get('allow_send') is True and not has_send_veto(text):
        return True
    return authorizes_group_send(text)
