from dataclasses import replace
import pytest

from qq_group_auditor.audit_store import AuditStore
from qq_group_auditor.config import normalize_config
from qq_group_auditor.models import GroupMemberDecrease, GroupMemberIncrease, ReviewDecision
from qq_group_auditor.service import AuditService
from test_service import FakeReviewer, FakePlatform, FakeNotifier, FailingNotifier, group_config, request
from test_main import (
    FakeContext, FakeNoticeEvent, FakeRequestEvent, import_main, plugin_config,
    deliver_request, drain_reviews,
)


@pytest.mark.parametrize('subtype,operator,bot,user,blocked', [
    ('kick', '30001', '99999', '20002', True),
    ('kick', '99999', '99999', '20002', False),
    ('leave', '30001', '99999', '20002', False),
    ('kick_me', '30001', '99999', '99999', False),
    ('kick', '30001', '99999', '99999', False),
    ('kick', '', '99999', '20002', False),
    ('kick', '0', '99999', '20002', False),
    ('kick', '30001', '', '20002', False),
    ('kick', '20002', '99999', '20002', False),
])
def test_kick_identity_scope_and_restart(tmp_path, subtype, operator, bot, user, blocked):
    path = tmp_path / 'audit.sqlite3'
    event = GroupMemberDecrease('123', user, operator, subtype, 1000, bot)
    store = AuditStore(path)
    first = store.record_leave(platform_id='napcat-1', event=event)
    assert store.record_leave(platform_id='napcat-1', event=event) == (first[0], False)
    store.close()
    store = AuditStore(path)
    assert store.has_admin_kick(platform_id='napcat-1', group_id='123', user_id=user) is blocked
    assert not store.has_admin_kick(platform_id='other', group_id='123', user_id=user)
    assert not store.has_admin_kick(platform_id='napcat-1', group_id='456', user_id=user)
    store.close()


@pytest.mark.parametrize('kick_bot,blocked', [('99999', True), ('', False)])
def test_leave_uses_bot_identity_from_kick_event(tmp_path, kick_bot, blocked):
    store = AuditStore(tmp_path / 'audit.sqlite3')
    store.record_join(platform_id='napcat-1',
                      event=GroupMemberIncrease('123', '20002', '30001', 'approve', 800, ''),
                      nickname='')
    store.record_leave(platform_id='napcat-1',
                       event=GroupMemberDecrease('123', '20002', '30001', 'kick', 900, kick_bot))
    assert store.has_admin_kick(platform_id='napcat-1', group_id='123', user_id='20002') is blocked
    store.close()


@pytest.mark.parametrize('kind', ['application', 'invite'])
@pytest.mark.parametrize('action', ['ignore', 'reject', 'invalid'])
async def test_blacklist_precedes_model_invite_and_failure_policy(kind, action):
    reviewer = FakeReviewer(ReviewDecision(True, '会通过'))
    platform, notifier = FakePlatform(), FakeNotifier()
    cfg = group_config(blacklist_qq_ids=['20001'], blacklist_action=action,
                       blacklist_reject_reason='请联系管理员', invite_action='approve',
                       failure_action='reject', notify_on_ignore=True, notify_on_reject=True)
    req = replace(request(), request_kind=kind)
    result = await AuditService(reviewer, platform, notifier).handle_request(cfg, req)
    assert reviewer.calls == 0
    if action == 'reject':
        assert platform.actions == [(req, False, '请联系管理员')]
        assert result.platform_status == 'succeeded'
    else:
        assert not platform.actions
        assert result.action == 'ignore'
    assert '黑名单' in notifier.notices[0][1]


async def test_blacklist_reject_failure():
    platform = FakePlatform()
    platform.fail = True
    result = await AuditService(FakeReviewer(ReviewDecision(True, '')), platform, FakeNotifier()).handle_request(
        group_config(blacklist_qq_ids=['20001'], blacklist_action='reject'), request())
    assert result.action == 'error'
    assert result.platform_status == 'failed'


async def test_blacklist_notice_failure_does_not_change_confirmed_rejection():
    platform = FakePlatform()
    result = await AuditService(FakeReviewer(ReviewDecision(True, '')), platform, FailingNotifier()).handle_request(
        group_config(blacklist_qq_ids=['20001'], blacklist_action='reject', notify_on_reject=True), request())
    assert result.action == 'reject'
    assert result.platform_status == 'succeeded'
    assert len(platform.actions) == 1


def test_blacklist_config_normalization():
    cfg = normalize_config({'group_audits': [{'group_id': '123', 'auto_blacklist_on_kick': 'false',
        'blacklist_qq_ids': [20001, '20001', '', ' 20002 '],
        'blacklist_exempt_qq_ids': [20002], 'blacklist_action': 'invalid', 'blacklist_reject_reason': ''}]})
    g = cfg['group_audits'][0]
    assert g['blacklist_qq_ids'] == ['20001', '20002']
    assert g['blacklist_exempt_qq_ids'] == ['20002']
    assert g['auto_blacklist_on_kick'] is False
    assert g['blacklist_action'] == 'ignore'
    assert g['blacklist_reject_reason']


def kick(plugin, *, user='20002', time=900):
    plugin._handle_member_decrease(FakeNoticeEvent({}),
        GroupMemberDecrease('123', user, '30001', 'kick', time, '99999'))


@pytest.mark.parametrize('action', ['ignore', 'reject'])
@pytest.mark.parametrize('comment', ['关键词答案', ''])
async def test_live_and_catch_up_blacklist_without_llm_or_empty_answer_wait(monkeypatch, action, comment):
    module, _ = import_main(monkeypatch)
    cfg = plugin_config()
    cfg['group_audits'][0].update(blacklist_action=action, invite_action='approve', audit_log_enabled=False)
    plugin = module.QQGroupAuditorPlugin(FakeContext(), cfg)
    writes = []
    async def write(*args, **kwargs):
        writes.append(kwargs)
    monkeypatch.setattr(module, 'set_group_request', write)
    kick(plugin)
    ev = FakeRequestEvent()
    ev.message_obj.raw_message.update(comment=comment, time=1000, self_id=99999)
    await deliver_request(plugin, ev)
    assert not plugin._pending_empty_reviews
    # Same event and later system-message replay cannot call the platform twice.
    await deliver_request(plugin, ev)
    item = {'group_id': '123', 'requester_uin': '20002', 'request_id': 'flag-1',
            'request_time': 1000, 'message': comment}
    await plugin._reconcile_system_request(item=item, platform_id='napcat-1', now=1100, allow_catch_up=True)
    await drain_reviews(plugin)
    assert not plugin.context.llm_calls
    assert len(writes) == (1 if action == 'reject' else 0)
    assert not writes or writes[0]['approve'] is False
    # New flag through catch-up, where self_id is absent, must also be protected.
    item.update(request_id='new-flag', request_time=1200)
    await plugin._reconcile_system_request(item=item, platform_id='napcat-1', now=1300, allow_catch_up=True)
    await drain_reviews(plugin)
    assert not plugin.context.llm_calls
    assert len(writes) == (2 if action == 'reject' else 0)
    await plugin.terminate()


def test_manual_blacklist_overrides_exemption_and_auto_toggle(monkeypatch):
    module, _ = import_main(monkeypatch)
    plugin = module.QQGroupAuditorPlugin(FakeContext(), plugin_config())
    kick(plugin)
    req = replace(request(), applicant_qq='20002')
    group = plugin.config['group_audits'][0]
    assert plugin._blacklist_reason(req, 'napcat-1')
    group['blacklist_exempt_qq_ids'] = ['20002']
    assert not plugin._blacklist_reason(req, 'napcat-1')
    group['blacklist_qq_ids'] = ['20002']
    group['auto_blacklist_on_kick'] = False
    assert plugin._blacklist_reason(req, 'napcat-1')
    group['blacklist_qq_ids'] = []
    assert not plugin._blacklist_reason(req, 'napcat-1')
    plugin.audit_store.close()


@pytest.mark.parametrize('stage', ['model', 'approval_queue'])
async def test_kick_arriving_during_review_cannot_pass(monkeypatch, stage):
    module, _ = import_main(monkeypatch)
    plugin = module.QQGroupAuditorPlugin(FakeContext(), plugin_config())
    writes = []
    async def write(*args, **kwargs):
        writes.append(kwargs)
    async def llm(**kwargs):
        kick(plugin)
        return type('Response', (), {'completion_text': '{"approve":true,"reason":"符合"}'})()
    async def guard(**kwargs):
        kick(plugin)
        return await kwargs['action']()
    monkeypatch.setattr(module, 'set_group_request', write)
    if stage == 'model':
        monkeypatch.setattr(plugin.context, 'llm_generate', llm)
    else:
        monkeypatch.setattr(plugin.guard, 'run', guard)
    await deliver_request(plugin, FakeRequestEvent())
    assert not writes
    assert plugin.audit_store.has_review_action(1)
    await plugin.terminate()


async def test_blacklist_reject_uses_existing_queue_delay_and_reason(monkeypatch):
    module, _ = import_main(monkeypatch)
    cfg = plugin_config()
    cfg['group_audits'][0].update(blacklist_qq_ids=['20002'], blacklist_action='reject',
                                 blacklist_reject_reason='请联系管理员',
                                 review_min_seconds=20, review_max_seconds=25)
    plugin = module.QQGroupAuditorPlugin(FakeContext(), cfg)
    queued, writes = [], []
    async def guard(**kwargs):
        queued.append(kwargs)
        return await kwargs['action']()
    async def write(*args, **kwargs):
        writes.append(kwargs)
    monkeypatch.setattr(plugin.guard, 'run', guard)
    monkeypatch.setattr(module, 'set_group_request', write)
    await deliver_request(plugin, FakeRequestEvent())
    assert len(queued) == 1 and queued[0]['group'] == '123'
    assert 19.9 <= queued[0]['delay'][0] <= 25
    assert writes[0]['reason'] == '请联系管理员' and writes[0]['approve'] is False
    assert not plugin.context.llm_calls
    await plugin.terminate()
