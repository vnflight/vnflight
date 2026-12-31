"""SDK field reuse and animated application through real HTTP input receipts."""
import json
from types import SimpleNamespace as N

import pytest

from native_input_submission_helpers import FIXTURES, EndInteraction, execute_sdk
from test_native_input_contract import synthetic_privacy_model
from test_session_runtime import running_bridge

SDK = json.loads((FIXTURES / 'engine_input_wait_ownership.json').read_text(encoding='utf-8'))


def screen_value_sdk(p):
    renpy = p.renpy
    renpy.object, renpy.pure = N(Object=type('Object', (), {})), lambda value: value
    renpy.restart_interaction = lambda: None
    sdk = dict(renpy=renpy, FieldEquality=type('FieldEquality', (), {}))
    rows = SDK[p.version]
    execute_sdk(rows['InputValue'], sdk)
    if '__GenericInputValue' in rows:
        execute_sdk(rows['__GenericInputValue'], sdk)
        # Match Ren'Py's RPY private-name rewriting under plain CPython.
        sdk['_ScreenVariableInputValue__GenericInputValue'] = sdk['__GenericInputValue']
    execute_sdk(rows['ScreenVariableInputValue'], sdk)
    return sdk


def screen_value(m):
    """Use actual SDK ScreenVariableInputValue and its redraw synchronization."""
    sdk = screen_value_sdk(m.p)
    renpy = m.p.renpy
    owner = m.p.current.scene_lists.screens['screens', 'form']
    owner.scope['answer'] = ''
    renpy.display.screen.push_current_screen(owner)
    try:
        value = sdk['ScreenVariableInputValue']('answer')
    finally:
        renpy.display.screen.pop_current_screen()
    assert value.returnable is False and value.screen is owner
    m.selected.value, m.selected.changed = value, value.set_text
    sdk.update(inputs=[m.selected], input_values=[value], current_input_value=value,
        default_input_value=value, input_value_active=True)
    execute_sdk(SDK[m.p.version]['input_post_per_interact'], sdk)
    return owner, value, sdk['input_post_per_interact']


@pytest.mark.parametrize('version', SDK)
def test_shown_input_rearm_keeps_the_accepted_attempt(running_bridge, version):
    m = synthetic_privacy_model(version, running_bridge, '*')
    m.p.runtime.called_screen_owner = None
    m.refresh()
    req = m.ns['_vnf_request']
    request_id = req.request_id
    m.accept('answer', request_id)
    delivery, started = req.input_delivery, req.obs_start
    m.ns['vnf_player'].enabled = False
    m.p.runtime.poll_enabled_token = object()
    m.ns['_vnf_retire_request_poll']()
    m.ns['vnf_player'].enabled = True
    m.selected.mask = None
    m.ns['_vnf_execute_observation']()
    assert not m.writes and not any(e['type'] == 'input_resolved' for e in m.p.client.events)
    m.selected.mask = '*'
    m.refresh()
    assert req.request_id == request_id and req.obs_start == started
    assert req.input_delivery is delivery and delivery['input_nonce'] and delivery['masked']
    assert m.p.runtime.request_poll_owner['acquired']
    m.ns['_vnf_execute_observation']()
    receipt, = [e for e in m.p.client.events if e['type'] == 'input_resolved']
    assert receipt['success'] and receipt['masked'] and 'value' not in receipt
    assert receipt['input_nonce'] == delivery['input_nonce']


@pytest.mark.parametrize('version', SDK)
def test_shown_input_accepts_sdk_field_lists_without_game_iteration(running_bridge, version):
    class RevertableList(list):
        def __iter__(self):
            pytest.fail('must use native iteration')

    m = synthetic_privacy_model(version, running_bridge, '*')
    owner, value, _ = screen_value(m)
    m.refresh()
    check = m.ns['_vnf_input_callbacks_current']
    delivery = m.ns['_vnf_request'].input_delivery
    value.identity_fields = RevertableList(value.identity_fields)
    value.equality_fields = RevertableList(value.equality_fields)
    assert check(m.selected, delivery)
    value.identity_fields.append('another')
    assert not check(m.selected, delivery)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('change', ['variable', 'rearmed', 'scope', 'dotted-owner', 'writer', 'enter-list',
                                    'enter-override', 'declared-owner', 'declared-field', 'property-owner', 'declared-tuple'])
def test_shown_input_binds_writer_and_enter_at_publication(running_bridge, version, change):
    m = synthetic_privacy_model(version, running_bridge, '*')
    owner, value, _ = screen_value(m)
    owner.scope['other'] = ''
    original = owner.hero = N(name='')
    calls = []

    class Field:
        object, field = owner, 'hero.name'

        def set_text(self, text):
            self.object.hero.name = text

        def enter(self):
            calls.append('enter')

    if change.startswith('declared-'):
        class Custom:
            identity_fields = ('dest',)
            equality_fields = ('attr',)
            dest, attr = original, 'name'

            def set_text(self, text):
                setattr(self.dest, self.attr, text)

            def enter(self):
                calls.append('entered')

        if change == 'declared-tuple':
            class FieldRef(tuple):
                def __new__(cls, sink):
                    ref = tuple.__new__(cls, ('name',))
                    ref.sink = sink
                    return ref

            Custom.identity_fields = ()
            Custom.equality_fields = ('dest',)
            Custom.dest = FieldRef(original)
            Custom.set_text = lambda self, text: setattr(self.dest.sink, 'name', text)
        value = m.selected.value = Custom()
        m.selected.changed = value.set_text
    elif change in ('dotted-owner', 'property-owner'):
        if change == 'property-owner':
            Field.object = property(lambda self: calls.append('getter') or owner)
        m.selected.value = Field()
        m.selected.changed = m.selected.value.set_text
    elif change == 'enter-list':
        m.selected.action = [lambda: calls.append('first')]
        m.p.renpy.display.behavior.run = lambda actions: [action() for action in actions][-1]
    m.refresh()
    request_id = m.ns['_vnf_request'].request_id
    if change == 'rearmed':
        m.p.runtime.poll_enabled_token = object()
        m.refresh()
        assert m.ns['_vnf_request'].request_id == request_id
    m.accept('For A', request_id)
    if change in ('variable', 'rearmed'):
        value.variable = 'other'  # No intervening screen scrape.
    elif change == 'declared-tuple':
        owner.hero = N(name='')
        value.dest = FieldRef(owner.hero)
        m.refresh()
    elif change == 'declared-owner':
        value.dest = N(name='')
    elif change == 'declared-field':
        value.attr = 'other'
    elif change == 'scope':
        owner.scope = dict(owner.scope)
    elif change == 'writer':
        m.selected.changed = calls.append
    elif change == 'enter-override':
        value.enter = lambda: calls.append('new-enter')
    elif change in ('dotted-owner', 'property-owner'):
        owner.hero = N(name='')
        if change == 'dotted-owner':
            m.refresh()
    else:
        m.selected.action[0] = lambda: calls.append('second')
        m.refresh()
    for _ in range(2):
        m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and receipt['status'] == 'cancelled' and receipt['masked']
    assert 'For A' not in repr(receipt)
    assert owner.scope['answer'] == owner.scope['other'] == original.name == owner.hero.name == ''
    assert m.selected.content == '' and calls == []


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('change', ['equivalent', 'destination', 'retained', 'enter', 'filter'])
def test_native_field_binds_before_first_edit(version, change):
    from copy import copy
    from test_native_input_submission import scenario

    def draw(p, variable, returnable):
        root = p.current.scene_lists.screens['screens', 'custom_input']
        renpy = p.renpy
        renpy.display.screen.push_current_screen(root)
        try:
            value = sdk['ScreenVariableInputValue'](variable, returnable=returnable)
        finally:
            renpy.display.screen.pop_current_screen()
        field = copy(p.widgets['owned'])
        field.value, field.changed = value, value.set_text
        root.widgets['input'] = root.child.children[-1] = p.widgets['owned'] = field
        return root

    def prepare(p):
        draw(p, 'first', True).scope.update(first='', second='')

    def exercise(p):
        assert p.deliveries[0]['accepted']
        root = p.ns['_vnf_request'].poll_scope.input_screen_owner
        if change == 'retained':
            root.widgets['input'].value.variable = 'second'
        elif change == 'filter':
            field = root.widgets['input']
            def search(char):
                field.value.variable = 'second'
                return char
            field.allow = N(search=search)
        else:
            draw(p, 'second' if change == 'destination' else 'first', change != 'enter')
            p.ns['_vnf_input_after_draw']()
        try:
            p.ns['_vnf_execute_observation']()
        except EndInteraction as end:
            return end.value
        assert root.scope['first'] == root.scope['second'] == ''
        p.ns['_vnf_input_after_draw']()
        assert len(p.client.requests) == 2
        return 'reoffered'

    p = scenario(version, prepare=prepare, exercise=exercise)
    sdk = screen_value_sdk(p)
    # This fixture constructs the SDK class after shim init. Register the
    # exact class just as the real init-time discovery does.
    cls = sdk['ScreenVariableInputValue']
    p.runtime.input_discovery_types = {id(cls): (cls, 'ScreenVariableInputValue')}
    result = p.run()
    root = p.current.scene_lists.screens['screens', 'custom_input']
    receipt, = [e for e in p.client.events if e.get('input_nonce') == 'once']
    if change == 'equivalent':
        assert receipt['success'] and result == root.scope['first'] == 'abc123'
        assert root.scope['second'] == ''
    else:
        assert result == 'reoffered' and not receipt['success']
        assert 'before' in receipt['reason'] and 'abc123' not in repr(receipt)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('masked', (False, True), ids=('plain', 'masked'))
@pytest.mark.parametrize('next_value', (None, '', 'game-correction'), ids=('unchanged', 'cleared', 'changed'))
def test_completed_screen_variable_is_reoffered_only_when_native_content_changes(
        running_bridge, version, masked, next_value):
    m = synthetic_privacy_model(version, running_bridge, '*' if masked else None)
    owner, value, redraw = screen_value(m)
    wrong, correct = 'owned-wrong-answer', 'owned-correct-answer'
    m.refresh()
    first = m.ns['_vnf_request'].request_id
    m.accept(wrong, first)
    m.ns['_vnf_execute_observation']()
    assert owner.scope['answer'] == wrong and m.selected.content == wrong
    before = len(m.p.client.requests)
    for _ in range(3):
        m.refresh()
    assert len(m.p.client.requests) == before and m.ns['_vnf_request'].request_id is None
    if next_value is not None:
        value.set_text(next_value)  # Game validation, then actual SDK redraw sync.
        redraw()
        assert m.selected.content == next_value
    get_text = value.get_text
    value.get_text = lambda: pytest.fail('Discovery evaluated a game InputValue getter')
    try:
        for _ in range(3):
            m.refresh()
    finally:
        value.get_text = get_text
    second = m.ns['_vnf_request'].request_id
    assert len(m.p.client.requests) == before + int(next_value is not None)
    if next_value is None:
        assert second is None
    else:
        assert second and second != first and m.ns['_vnf_screen_input_owner'][0] is owner
        assert m.p.client.requests[-1]['default'] == ('' if masked else next_value)
        stale = m.peer.input_text(correct, request_id=first, wait=False, timeout=1)
        assert not stale.get('accepted') and not stale.get('confirmed')
        m.accept(correct, second)
        m.ns['_vnf_execute_observation']()
        code, receipt = m.peer._get('/input-result', params={'request_id': second})
        assert code == 200 and receipt['success'] and receipt['screen_open']
        assert owner.scope['answer'] == correct and m.selected.content == correct
        for _ in range(3):
            m.refresh()
        assert len(m.p.client.requests) == before + 1 and m.ns['_vnf_request'].request_id is None
    code, receipt = m.peer._get('/input-result', params={'request_id': first})
    assert code == 200 and receipt['status'] == 'resolved' and receipt['screen_open']
    if masked:
        public = json.dumps([m.p.client.requests, m.p.client.events, m.peer.state(), receipt])
        assert wrong not in public and correct not in public


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('masked', (True, False))
def test_retained_answer_can_be_corrected_after_a_rendered_form_click(
        running_bridge, version, masked):
    m = synthetic_privacy_model(version, running_bridge, '*' if masked else None)
    owner, value, redraw = screen_value(m)
    m.refresh()
    first = m.ns['_vnf_request'].request_id
    m.accept('Al', first)
    m.ns['_vnf_execute_observation']()
    redraw()
    m.refresh()
    assert m.peer.pending() is None

    frame = dict(owner=owner)
    def refresh():
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens',
            modal=False, texts=['Name too short'], _input_widgets=[((1,), m.selected)])],
            click_frame=frame)

    refresh()
    second = m.ns['_vnf_request'].request_id
    assert second and second != first and m.peer.pending()['id'] == second
    assert m.p.client.requests[-1]['default'] == ('' if masked else 'Al')
    assert not m.peer.input_text('Alice', request_id=first, wait=False, timeout=1).get('accepted')
    m.accept('Alice', second)
    m.ns['_vnf_execute_observation']()
    assert owner.scope['answer'] == m.selected.content == 'Alice'
    for _ in range(3):
        refresh()  # A retry of the same click frame cannot renew the request.
    assert len(m.p.client.requests) == 2 and m.peer.pending() is None


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('boundary', ('complete', 'prefix', 'disabled-before',
    'content-changed', 'widget-replaced', 'owner-replaced'))
def test_animated_disabled_field_preserves_applied_receipt_and_owner(
        running_bridge, version, boundary):
    m = synthetic_privacy_model(version, running_bridge, None)
    player = m.ns['vnf_player']
    player.allow_user_override, player.typing_speed, player.post_typing_delay = True, 10.0, 2.0
    now = [1000.0]
    m.ns['_vnf_time'] = N(time=lambda: now[0])
    m.ns['_vnf_clock'] = lambda: now[0]
    text, submits, replacement_writes = 'owned-answer', [], []
    original = m.selected
    original.value = N(enter=lambda: submits.append('submit'))
    def changed(value):
        m.writes.append(value)
        if value == (text[:2] if boundary == 'prefix' else text):
            original.editable = False
    original.changed = changed
    m.refresh()
    request_id = m.ns['_vnf_request'].request_id
    if boundary == 'disabled-before':
        original.content, original.editable = text, False
    m.accept(text, request_id)
    current_widget = original
    def refresh():
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens',
            modal=False, texts=['Owned form'], _input_widgets=[((1,), current_widget)])])
    for index in range(1, len(text) + 1):
        now[0] = 1000 + (index + .1) / 10
        m.ns['_vnf_observation_tick']()
        if index == len(text):
            if boundary == 'content-changed':
                original.content = 'changed-by-game'
            elif boundary == 'widget-replaced':
                current_widget = m.p.Input(dict(default=text, editable=False, allow=None,
                    exclude='{}', length=None, pixel_width=None, mask=None))
                current_widget._location, current_widget.value = original._location, original.value
                current_widget.changed = replacement_writes.append
            elif boundary == 'owner-replaced':
                old = m.p.current.scene_lists.screens['screens', 'form']
                m.p.current.scene_lists.screens['screens', 'form'] = N(**vars(old))
        refresh()  # Native redraw can discover disabled state before the delay expires.
    for stamp in (1005.0, 1035.0):
        now[0] = stamp
        m.ns['_vnf_observation_tick']()
        refresh()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    replay = m.peer.input_text(text, request_id=request_id, wait=False, timeout=1)
    assert code == 200 and not submits and not replacement_writes
    if boundary == 'complete':
        assert receipt['status'] == 'resolved' and receipt['success'] and receipt['screen_open'], receipt
        assert receipt['value'] == text and replay['confirmed'] and original.content == text
    else:
        assert receipt['status'] == 'cancelled' and not replay.get('confirmed'), receipt
    expected = [] if boundary == 'disabled-before' else [text[:i] for i in range(1,
        (2 if boundary == 'prefix' else len(text)) + 1)]
    assert m.writes == expected
    if boundary == 'content-changed':
        assert original.content == 'changed-by-game'


ROW_STORAGES = ('dict', 'slots', 'unreadable', 'metadata', 'tuple-with-state', 'named-field', 'owned',
                'shared-table', 'table-key')
# Values whose destination is complete: the owning object and the name in it.
COMPLETE_DESTINATIONS = ('owned', 'table-key')


def custom_row_form(m, version, storage):
    """Rows from one declaration, each with its own custom InputValue destination.

    The values hold their destination in an attribute, in __slots__, nowhere
    readable, beside equal metadata, in a tuple subclass, under a shared
    field name on separate records, on an owning `object` with its field (a
    complete destination), as entries of one shared table selected by an
    attribute the SDK does not know, or by the table's `key` (complete).
    Returns (row, draw, first, second, first_log, second_log).
    """
    renpy = m.p.renpy
    renpy.object, renpy.pure = N(Object=object), lambda value: value
    sdk = dict(renpy=renpy)
    execute_sdk(SDK[version]['InputValue'], sdk)
    execute_sdk(SDK[version]['input_post_per_interact'], sdk)
    elsewhere, records, table = {}, {}, {}

    class FieldRef(tuple):
        # Equal tuple contents; the row's own history rides on the instance.
        def __new__(cls, history):
            ref = tuple.__new__(cls, ('notes',))
            ref.history = history
            return ref

    class Record(object):
        def __init__(self, notes):
            self.notes = notes

    class RowValue(sdk['InputValue']):
        if storage == 'slots':
            __slots__ = ('destination',)
        elif storage in ('unreadable', 'metadata'):
            __slots__ = ('max_length',) if storage == 'metadata' else ()
            destination = property(lambda self: elsewhere[id(self)],
                lambda self, value: elsewhere.__setitem__(id(self), value))

        def __init__(self, destination):
            if storage == 'tuple-with-state':
                self.destination = FieldRef(destination)
            elif storage == 'named-field':
                # Each row's own record, with the same field name on both.
                self.field = 'notes'
                self.destination = records.setdefault(id(destination), {'notes': destination})
            elif storage == 'owned':
                self.object = records.setdefault(id(destination), Record(destination))
                self.field = 'notes'
            elif storage in ('shared-table', 'table-key'):
                self.dict = table
                self.record = records.setdefault(id(destination), 'row-%d' % len(records))
                table[self.record] = destination
                if storage == 'table-key':
                    self.key = self.record
            else:
                self.destination = destination
            if storage == 'metadata':
                self.max_length = 40
        def history(self):
            if storage == 'tuple-with-state':
                return self.destination.history
            if storage == 'named-field':
                return self.destination[self.field]
            if storage == 'owned':
                return getattr(self.object, self.field)
            if storage in ('shared-table', 'table-key'):
                return self.dict[self.record]
            return self.destination
        def get_text(self):
            return self.history()[-1] if self.history() else ''
        def set_text(self, text):
            self.history().append(text)

    def row(destination, value=None):
        # Like the SDK Input, a new widget starts from its value's text.
        value = value or RowValue(destination)
        widget = m.p.Input(dict(default=value.get_text(), editable=True, allow=None, exclude='{}',
            length=None, pixel_width=None, mask=None))
        widget._location, widget.value, widget.changed = ('rows.rpy', 40), value, value.set_text
        return widget

    first_log, second_log = [], []
    first = m.selected
    first._location, first.value = ('rows.rpy', 40), RowValue(first_log)
    first.changed = first.value.set_text
    second = row(second_log)
    owner = m.p.current.scene_lists.screens['screens', 'form']

    def draw(fields, label):
        sdk.update(inputs=fields, input_values=[f.value for f in fields],
            default_input_value=fields[0].value, input_value_active=True)
        sdk['current_input_value'] = fields[0].value
        sdk['input_post_per_interact']()
        # The SDK makes every widget showing the active value editable.
        assert [f.editable for f in fields] == [f.value is fields[0].value for f in fields]
        owner.child.children[:] = fields
        owner.widgets = {str(i): field for i, field in enumerate(fields)}
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens', modal=False,
            texts=[label], _input_widgets=[((i,), field) for i, field in enumerate(fields)])])

    return row, draw, first, second, first_log, second_log


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('redraw', ('retained', 'rewrapped', 'rebuilt', 'first-removed'))
@pytest.mark.parametrize('storage', ROW_STORAGES)
def test_repeated_custom_value_rows_keep_an_accepted_answer_on_its_own_row(
        running_bridge, version, redraw, storage):
    """The ordinal of a removed row moves to its sibling; the answer never follows.

    A repeated field keeps the answer only on its original widget still
    showing its original value; rows rebuilt or rewrapped are asked again.
    Rows whose complete destinations differ are not repeated at all.
    """
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, first, second, first_log, second_log = custom_row_form(m, version, storage)
    draw([first, second], 'Passenger A')
    request_id = m.ns['_vnf_request'].request_id
    assert m.p.client.requests[-1]['prompt'].startswith('Passenger A')
    m.accept('For passenger A', request_id)
    if redraw == 'retained':
        draw([first, second], 'Passenger A')
    elif redraw == 'rewrapped':
        # New widgets wrapping the original InputValue objects.
        draw([row(None, first.value), row(None, second.value)], 'Passenger A')
    elif redraw == 'rebuilt':
        # A screen update rebuilds both rows around the same destinations.
        draw([row(first_log), row(second_log)], 'Passenger A')
    else:
        draw([second], 'Passenger B')
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200
    # Rows with complete distinct destinations have distinct keys: not repeated.
    repeated = storage not in COMPLETE_DESTINATIONS
    if redraw == 'first-removed' or (redraw in ('rebuilt', 'rewrapped') and repeated):
        assert receipt['status'] == 'cancelled' and not receipt.get('success'), receipt
        assert first_log == [] and second_log == []
        assert m.ns['_vnf_request'].request_id not in (None, request_id)
        if redraw == 'first-removed':
            assert m.p.client.requests[-1]['prompt'].startswith('Passenger B')
    else:
        assert receipt['status'] == 'resolved' and receipt['success'], receipt
        assert receipt['value'] == 'For passenger A'
        assert first_log == ['For passenger A'] and second_log == []


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('storage', ROW_STORAGES)
def test_a_form_shrunk_to_one_row_asks_and_delivers_its_own_answer_once(
        running_bridge, version, storage):
    """Accept A, remove A, answer B's own new request, redraw B: B gets it once."""
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, first, second, first_log, second_log = custom_row_form(m, version, storage)
    draw([first, second], 'Passenger A')
    first_id = m.ns['_vnf_request'].request_id
    m.accept('For passenger A', first_id)
    draw([second], 'Passenger B')
    code, old = m.peer._get('/input-result', params={'request_id': first_id})
    assert code == 200 and old['status'] == 'cancelled' and first_log == [] and second_log == []
    second_id = m.ns['_vnf_request'].request_id
    assert second_id not in (None, first_id)
    m.accept('For passenger B', second_id)
    # B is now a lone field: a routine redraw rebuilds it around its history.
    draw([row(second_log)], 'Passenger B')
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': second_id})
    assert code == 200
    assert receipt['status'] == 'resolved' and receipt['success'], receipt
    assert second_log == ['For passenger B'] and first_log == []
    for _ in range(2):
        draw([row(second_log)], 'Passenger B')
        m.ns['_vnf_execute_observation']()
    assert second_log == ['For passenger B']


@pytest.mark.parametrize('version', SDK)
def test_two_widgets_showing_one_value_keep_its_answer(running_bridge, version):
    """Two unchanged views of the same InputValue are one field: written once."""
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, first, second, first_log, second_log = custom_row_form(m, version, 'dict')
    mirror = row(None, first.value)
    draw([first, mirror], 'Shared field')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('typed', request_id)
    draw([first, mirror], 'Shared field')
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and receipt['status'] == 'resolved' and receipt['success'], receipt
    assert first_log == ['typed']


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('ending', ('completed', 'cancelled'))
def test_an_ended_request_releases_the_fields_it_was_asked_about(running_bridge, version, ending):
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, first, second, first_log, second_log = custom_row_form(m, version, 'dict')
    draw([first, second], 'Passenger A')
    request_id = m.ns['_vnf_request'].request_id
    runtime = m.ns['_vnf_runtime']
    assert runtime.input_field_evidence['request_id'] == request_id
    m.accept('For passenger A', request_id)
    if ending == 'completed':
        m.ns['_vnf_execute_observation']()
    else:
        draw([second], 'Passenger B')
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and receipt['status'] == ('resolved' if ending == 'completed' else 'cancelled')
    evidence = runtime.input_field_evidence
    if ending == 'completed':
        assert runtime._vnf_synthetic_input_req is None and evidence is None
    else:
        # The surviving row's own new request holds only its own record.
        assert evidence['request_id'] == runtime._vnf_synthetic_input_req != request_id
        assert evidence['widgets'] == [second] and not evidence['sibling_widgets']


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('callback', (False, True), ids=('no-callback', 'shared-callback'))
@pytest.mark.parametrize('redraw', ('retained', 'first-removed'))
def test_plain_repeated_fields_never_hand_an_answer_to_a_sibling(
        running_bridge, version, callback, redraw):
    """Plain Input rows without an InputValue go through the same sibling rule."""
    m = synthetic_privacy_model(version, running_bridge, None)
    first = m.selected
    second = m.p.Input(dict(default='', editable=False, allow=None, exclude='{}',
        length=None, pixel_width=None, mask=None))
    second._location = first._location
    first.changed = second.changed = m.writes.append if callback else None
    owner = m.p.current.scene_lists.screens['screens', 'form']

    def draw(fields):
        owner.child.children[:] = fields
        owner.widgets = {str(i): field for i, field in enumerate(fields)}
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens', modal=False,
            texts=['Field'], _input_widgets=[((i,), field) for i, field in enumerate(fields)])])

    draw([first, second])
    request_id = m.ns['_vnf_request'].request_id
    m.accept('A text', request_id)
    if redraw == 'first-removed':
        second.editable = True
        draw([second])
    else:
        draw([first, second])
    try:
        m.ns['_vnf_execute_observation']()
    except EndInteraction as event:  # A plain field without a callback returns its text.
        assert not callback and event.args == ('A text',)
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and not second.content
    if redraw == 'first-removed':
        assert receipt['status'] == 'cancelled' and m.writes == [], receipt
    else:
        assert receipt['status'] == 'resolved', receipt


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('shape', ('table-column', 'identity-only'))
@pytest.mark.parametrize('redraw', ('retained-first', 'retained-second', 'rebuilt-second'))
def test_a_destination_shared_by_sibling_rows_proves_nothing(running_bridge, version, shape, redraw):
    """Rows editing one column of different records, or declaring only a shared owner."""
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, first, second, first_log, second_log = custom_row_form(m, version, 'dict')
    table = {'A': {'notes': first_log}, 'B': {'notes': second_log}}

    class Cell(type(first.value)):
        if shape == 'identity-only':
            identity_fields = ('dict',)
        def __init__(self, record):
            self.dict, self.record = table, record
            if shape == 'table-column':
                self.key = 'notes'
        def history(self):
            return self.dict[self.record]['notes']

    first.value, second.value = Cell('A'), Cell('B')
    first.changed, second.changed = first.value.set_text, second.value.set_text
    draw([first, second], 'Row A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('Answer for A', request_id)
    if redraw == 'retained-first':
        draw([first, second], 'Row A')
    elif redraw == 'retained-second':
        draw([second], 'Row B')
    else:
        draw([row(None, Cell('B'))], 'Row B')
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and second_log == []
    if redraw == 'retained-first':
        assert receipt['status'] == 'resolved' and first_log == ['Answer for A'], receipt
    else:
        assert receipt['status'] == 'cancelled' and first_log == [], receipt


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('variables', (('first', 'second'), ('answer', 'answer')), ids=('distinct', 'shared'))
@pytest.mark.parametrize('arrival', ('initial', 'late'))
def test_rebuilt_sdk_rows_keep_an_answer_only_when_not_repeated(running_bridge, version, variables, arrival):
    """SDK ScreenVariableInputValue rows rebuilt by a screen update.

    Rows with distinct variables are separate fields. Rows sharing one
    variable are repeated, also when the second appears only after the
    question was asked, and a rebuild of a repeated field is asked again.
    """
    m = synthetic_privacy_model(version, running_bridge, None)
    renpy = m.p.renpy
    renpy.object, renpy.pure = N(Object=type('Object', (), {})), lambda value: value
    renpy.restart_interaction = lambda: None
    # Ren'Py defines the SDK input values in the store module.
    sdk = dict(renpy=renpy, FieldEquality=type('FieldEquality', (), {}), __name__='store')
    rows = SDK[version]
    execute_sdk(rows['InputValue'], sdk)
    if '__GenericInputValue' in rows:
        execute_sdk(rows['__GenericInputValue'], sdk)
        sdk['_ScreenVariableInputValue__GenericInputValue'] = sdk['__GenericInputValue']
    execute_sdk(rows['ScreenVariableInputValue'], sdk)
    execute_sdk(rows['input_post_per_interact'], sdk)
    owner = m.p.current.scene_lists.screens['screens', 'form']
    owner.scope.update({name: '' for name in variables})

    def row(variable, widget=None):
        renpy.display.screen.push_current_screen(owner)
        try:
            value = sdk['ScreenVariableInputValue'](variable)
        finally:
            renpy.display.screen.pop_current_screen()
        widget = widget or m.p.Input(dict(default='', editable=True, allow=None, exclude='{}',
            length=None, pixel_width=None, mask=None))
        widget._location, widget.value, widget.changed = ('rows.rpy', 40), value, value.set_text
        return widget

    def draw(fields):
        sdk.update(inputs=fields, input_values=[f.value for f in fields],
            default_input_value=fields[0].value, current_input_value=fields[0].value,
            input_value_active=True)
        sdk['input_post_per_interact']()
        owner.child.children[:] = fields
        owner.widgets = {str(i): field for i, field in enumerate(fields)}
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens', modal=False,
            texts=['Row A'], _input_widgets=[((i,), field) for i, field in enumerate(fields)])])

    first, second = row(variables[0], m.selected), row(variables[1])
    draw([first] if arrival == 'late' else [first, second])
    request_id = m.ns['_vnf_request'].request_id
    m.accept('Answer for A', request_id)
    if arrival == 'late':
        draw([first, second])
    draw([row(variables[0]), row(variables[1])])  # A screen update rebuilds both rows.
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200
    if variables[0] != variables[1]:
        assert receipt['status'] == 'resolved' and receipt['success'], receipt
        assert owner.scope['first'] == 'Answer for A' and owner.scope['second'] == ''
    else:
        # Both rows name one destination: nothing tells the rebuilt rows apart.
        assert receipt['status'] == 'cancelled' and owner.scope['answer'] == '', receipt


def _sequence_b_initial_removed(form):
    form.draw([form.a, form.b])
    form.accept()
    form.draw([form.b])


def _sequence_b_initial_rebuilt(form):
    form.draw([form.a, form.b])
    form.accept()
    form.draw([form.row(form.a_log), form.row(form.b_log)])


def _sequence_b_late_then_rebuilt(form):
    form.draw([form.a])
    form.accept()
    form.draw([form.a, form.b])
    form.draw([form.row(form.b_log)])


def _sequence_b_late_then_a_rebuilt(form):
    form.draw([form.a])
    form.accept()
    form.draw([form.a, form.b])
    form.draw([form.row(form.a_log)])


def _sequence_b_late_a_kept(form):
    form.draw([form.a])
    form.accept()
    form.draw([form.a, form.b])
    form.draw([form.a, form.b])


def _sequence_a_rebound_to_b_value(form):
    form.draw([form.a, form.b])
    form.accept()
    form.a.value = form.b.value
    form.a.changed = form.b.value.set_text
    form.draw([form.a])


def _sequence_two_widgets_share_a_value(form):
    mirror = form.row(None, form.a.value)
    form.draw([form.a, mirror])
    form.accept()
    form.draw([form.a, mirror])


def _sequence_single_row_rebuilt(form):
    form.draw([form.a])
    form.accept()
    for _ in range(3):
        form.draw([form.row(form.a_log)])


# (sequence, whether A receives its answer; otherwise the request is cancelled)
ANSWER_SEQUENCES = [
    (_sequence_b_initial_removed, False),
    (_sequence_b_initial_rebuilt, False),
    (_sequence_b_late_then_rebuilt, False),
    (_sequence_b_late_then_a_rebuilt, False),
    (_sequence_b_late_a_kept, True),
    (_sequence_a_rebound_to_b_value, False),
    (_sequence_two_widgets_share_a_value, True),
    (_sequence_single_row_rebuilt, True),
]


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('sequence, delivered', ANSWER_SEQUENCES,
                         ids=[sequence.__name__[len('_sequence_'):] for sequence, _ in ANSWER_SEQUENCES])
def test_an_accepted_answer_reaches_its_own_row_once_or_is_cancelled(
        running_bridge, version, sequence, delivered):
    """Invariant: A receives its accepted answer exactly once, or the request is
    cancelled; B never receives it, whatever the redraws do in between."""
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    accepted, shown = [], []

    def accept():
        accepted.append(m.ns['_vnf_request'].request_id)
        m.accept('For A', accepted[0])

    def show(fields):
        shown[:] = fields
        draw(fields, 'Entry')

    form = N(row=row, draw=show, a=a, b=b, a_log=a_log, b_log=b_log, accept=accept)
    sequence(form)
    m.ns['_vnf_execute_observation']()
    delivered_writes = a_log.count('For A')
    for _ in range(2):  # Later redraws of the same rows.
        draw(list(shown), 'Entry')
        m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': accepted[0]})
    assert code == 200 and 'For A' not in b_log
    if delivered:
        assert receipt['status'] == 'resolved' and receipt['success'], receipt
        assert delivered_writes == 1 and receipt['value'] == 'For A'
        if sequence is _sequence_two_widgets_share_a_value:
            # The SDK's own redraw sync passes the value's text to the second,
            # stale view's callback; the shim delivered once.
            assert set(a_log) == {'For A'}
        else:
            assert a_log == ['For A']  # The later redraws delivered nothing more.
    else:
        assert receipt['status'] == 'cancelled' and 'For A' not in a_log, receipt


@pytest.mark.parametrize('version', SDK)
def test_after_a_is_removed_b_receives_its_own_answer_once(running_bridge, version):
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    draw([a, b], 'Entry')
    first_id = m.ns['_vnf_request'].request_id
    m.accept('For A', first_id)
    draw([b], 'Entry')
    second_id = m.ns['_vnf_request'].request_id
    assert second_id not in (None, first_id)
    m.accept('For B', second_id)
    for _ in range(3):
        draw([row(b_log)], 'Entry')
        m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': second_id})
    assert code == 200 and receipt['status'] == 'resolved', receipt
    assert b_log == ['For B'] and a_log == []


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('when', ('unchanged', 'before-typing', 'while-typing'))
def test_a_field_switched_to_another_row_is_never_typed_into(running_bridge, version, when):
    """The repeated field's binding is checked before each write and before Enter.

    Switched after discovery but before typing: nothing is written and the
    request is cancelled. Switched by the field's own changed callback after
    the first line: the original row keeps what it received, the rest is not
    typed, Enter is not pressed, and the outcome says typing started there.
    """
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    entered = []
    for value in (a.value, b.value):
        value.enter = lambda: entered.append(True)
    a.multiline = True

    def rebind():
        a.value, a.changed = b.value, b.value.set_text

    if when == 'while-typing':
        write_first = a.value.set_text
        def changed(text):
            write_first(text)
            rebind()
        a.changed = changed
    draw([a, b], 'Entry')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('left\nright', request_id)
    draw([a, b], 'Entry')
    if when == 'before-typing':
        rebind()
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and b_log == [] and entered == ([True] if when == 'unchanged' else [])
    if when == 'unchanged':
        assert receipt['status'] == 'resolved' and a_log[-1] == 'left\nright', receipt
    elif when == 'before-typing':
        assert not receipt.get('success') and a_log == [], receipt
        assert 'before any text was typed' in receipt['reason']
        # A cancellation before Enter is never an unconfirmed submission.
        assert 'outcome_unconfirmed' not in receipt and 'Enter was pressed' not in receipt['reason']
    else:
        assert not receipt.get('success') and a_log == ['left'], receipt
        # The callback that received the text also rebound the field, so what
        # the field holds now is not proven to be what it received.
        assert 'Typing started in the original field' in receipt['reason'], receipt
        assert "'left'" not in receipt['reason'] and 'Enter was not pressed' in receipt['reason']
        assert 'outcome_unconfirmed' not in receipt
    assert m.ns['_vnf_runtime'].input_field_evidence is None or (
        m.ns['_vnf_runtime'].input_field_evidence['request_id'] != request_id)


@pytest.mark.parametrize('version', SDK)
def test_a_form_rebuilding_its_rows_every_time_says_why_it_cancels(running_bridge, version):
    m = synthetic_privacy_model(version, running_bridge, None)
    row, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    draw([a, b], 'Entry')
    reasons = []
    for _ in range(3):
        request_id = m.ns['_vnf_request'].request_id
        m.accept('For A', request_id)
        draw([row(a_log), row(b_log)], 'Entry')
        m.ns['_vnf_execute_observation']()
        code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
        assert code == 200 and receipt['status'] == 'cancelled' and a_log == [] and b_log == []
        reasons.append(receipt['reason'])
    assert reasons[0] == 'Input field is no longer editable.'
    assert all('rebuilds its fields on every redraw' in reason and 'nothing was written' in reason
               for reason in reasons[1:])


class Sink(object):
    def __init__(self):
        self.log = []

    def put(self, text):
        self.log.append(text)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('shape', ('bound-method', 'tuple', 'list', 'history'))
@pytest.mark.parametrize('redraw', ('single-rebuilt', 'rebuilt', 'first-removed'))
@pytest.mark.parametrize('declared', [False, True])
def test_rebuilt_custom_value_rows_match_fields_pointing_at_the_same_destination(
        running_bridge, version, shape, redraw, declared):
    """A screen update rebuilds each row's value with new method/tuple objects.

    A lone field keeps its answer when the rebuilt value points at the same
    places; a list is likely the destination itself, so only the same list
    object matches. Repeated rows are never matched by content: a rebuild
    or a removed row cancels the answer and asks again.
    """
    m = synthetic_privacy_model(version, running_bridge, None)
    renpy = m.p.renpy
    renpy.object, renpy.pure = N(Object=object), lambda value: value
    sdk = dict(renpy=renpy)
    execute_sdk(SDK[version]['InputValue'], sdk)
    execute_sdk(SDK[version]['input_post_per_interact'], sdk)

    class RowValue(sdk['InputValue']):
        if declared:
            equality_fields = ('target',)

        def __init__(self, sink, index):
            if shape == 'bound-method':
                self.target = sink.put
            elif shape == 'tuple':
                self.target = (sink, 'put', index)
            elif shape == 'list':
                self.target = [sink, ('put', index)]
            else:
                self.target = sink.history
        def get_text(self):
            return ''
        def set_text(self, text):
            if shape == 'history':
                self.target.append(text)
            else:
                (self.target if shape == 'bound-method' else self.target[0].put)(text)

    def row(sink, index, widget=None):
        widget = widget or m.p.Input(dict(default='', editable=True, allow=None,
            exclude='{}', length=None, pixel_width=None, mask=None))
        widget._location, widget.value = ('rows.rpy', 40), RowValue(sink, index)
        widget.changed = widget.value.set_text
        return widget

    sink_a, sink_b = Sink(), Sink()
    record = object()  # Both rows' separate histories start with one shared record.
    sink_a.history, sink_b.history = [record], [record]
    def written(sink):
        return sink.history[1:] if shape == 'history' else sink.log
    first, second = row(sink_a, 0, m.selected), row(sink_b, 1)
    shown = [first] if redraw == 'single-rebuilt' else [first, second]
    owner = m.p.current.scene_lists.screens['screens', 'form']

    def draw(fields, label):
        sdk.update(inputs=fields, input_values=[f.value for f in fields],
            default_input_value=fields[0].value, input_value_active=True)
        sdk['current_input_value'] = fields[0].value
        sdk['input_post_per_interact']()
        owner.child.children[:] = fields
        owner.widgets = {str(i): field for i, field in enumerate(fields)}
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens', modal=False,
            texts=[label], _input_widgets=[((i,), field) for i, field in enumerate(fields)])])

    draw(shown, 'Passenger A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('For passenger A', request_id)
    if redraw == 'single-rebuilt':
        for _ in range(3):  # Every redraw rebuilds the lone field's value.
            draw([row(sink_a, 0)], 'Passenger A')
    elif redraw == 'rebuilt':
        draw([row(sink_a, 0), row(sink_b, 1)], 'Passenger A')
    else:
        draw([second], 'Passenger B')
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200
    # A declared target also distinguishes two same-location rows
    # when each names a distinct bound method or (sink, index) tuple.
    distinct = declared and shape in ('tuple', 'bound-method') and redraw == 'rebuilt'
    if distinct or (redraw == 'single-rebuilt' and shape != 'list'):
        assert receipt['status'] == 'resolved' and receipt['success'], receipt
        assert written(sink_a) == ['For passenger A'] and written(sink_b) == []
    else:
        assert receipt['status'] == 'cancelled' and not receipt.get('success'), receipt
        assert written(sink_a) == [] and written(sink_b) == []


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('noticed_by', ('screen', 'typing'))
@pytest.mark.parametrize('masked', (False, True), ids=('plain', 'masked'))
def test_a_partial_write_is_reported_whichever_check_notices_the_switch(
        running_bridge, version, noticed_by, masked):
    """Progressive typing gave the first field 'x', then the field became the
    second row's. The screen refresh and the next typing tick both report
    the partial input (masked text is never quoted); the second row gets
    nothing."""
    m = synthetic_privacy_model(version, running_bridge, '*' if masked else None)
    _, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    player = m.ns['vnf_player']
    player.allow_user_override, player.typing_speed, player.post_typing_delay = True, 10.0, 2.0
    now = [1000.0]
    m.ns['_vnf_time'] = N(time=lambda: now[0])
    m.ns['_vnf_clock'] = lambda: now[0]
    draw([a, b], 'A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('xyz', request_id)
    now[0] = 1000.11
    m.ns['_vnf_observation_tick']()
    assert a_log == ['x'] and b_log == []
    a.value, a.changed = b.value, b.value.set_text
    if noticed_by == 'screen':
        draw([b], 'B')
    now[0] = 1000.21
    m.ns['_vnf_observation_tick']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and a_log == ['x'] and b_log == [] and not receipt['success'], receipt
    assert 'Enter was not pressed' in receipt['reason'], receipt
    if masked:
        assert 'part of the masked text' in receipt['reason'] and "'x'" not in receipt['reason']
    else:
        assert "received 'x'" in receipt['reason'], receipt


@pytest.mark.parametrize('version', SDK)
def test_a_callback_that_repurposes_the_field_is_not_quoted_as_its_input(running_bridge, version):
    """The first field's callback took 'left', rebound the widget to the
    second row and showed that row's text. The receipt does not attribute the
    new display text to the first field, and the second row gets nothing."""
    m = synthetic_privacy_model(version, running_bridge, None)
    _, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    a.multiline = True
    write_a = a.value.set_text

    def changed(text):
        write_a(text)
        a.value, a.changed, a.content = b.value, b.value.set_text, 'Next field'
    a.changed = changed
    draw([a, b], 'A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('left\nright', request_id)
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and a_log == ['left'] and b_log == [] and not receipt['success'], receipt
    assert 'Next field' not in receipt['reason'], receipt
    assert 'Typing started in the original field' in receipt['reason'], receipt


@pytest.mark.parametrize('version', SDK)
def test_a_field_that_displays_its_own_message_is_not_quoted_as_received(running_bridge, version):
    """The first field's callback accepted 'x' and then displayed a message
    of its own. When the second row appears, the receipt does not quote that
    message as the agent's text."""
    m = synthetic_privacy_model(version, running_bridge, None)
    _, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    write = a.value.set_text

    def changed(text):
        write(text)
        a.content = 'Entry accepted'
    a.changed = changed
    player = m.ns['vnf_player']
    player.allow_user_override, player.typing_speed, player.post_typing_delay = True, 10.0, 2.0
    now = [1000.0]
    m.ns['_vnf_time'] = N(time=lambda: now[0])
    m.ns['_vnf_clock'] = lambda: now[0]
    draw([a, b], 'A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('xyz', request_id)
    now[0] += .11
    m.ns['_vnf_observation_tick']()
    assert a_log == ['x'] and b_log == []
    draw([b], 'B')
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and not receipt['success'] and b_log == [], receipt
    assert 'Entry accepted' not in receipt['reason'], receipt
    assert 'Typing started in the original field' in receipt['reason'], receipt


@pytest.mark.parametrize('version', SDK)
def test_an_enter_callback_that_opens_another_field_keeps_enter_in_its_receipt(
        running_bridge, version):
    """The first field took the whole answer; its Enter callback opened the
    second field, whose redraw ran inside that callback. The one receipt says
    Enter was pressed (its result unconfirmed), never that it was not."""
    m = synthetic_privacy_model(version, running_bridge, None)
    _, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    pressed = []

    def enter():
        pressed.append(True)
        draw([b], 'B')
    a.value.enter = enter
    draw([a, b], 'A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('done', request_id)
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and pressed == [True] and a_log == ['done'] and b_log == [], receipt
    assert not receipt['success'], receipt
    assert 'Enter was not pressed' not in receipt['reason'], receipt
    assert 'Enter was pressed' in receipt['reason'], receipt


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('case', ('redraw', 'rebind', 'masked-redraw', 'masked-rebind', 'width'))
def test_an_enter_that_moves_to_another_field_says_enter_ran(running_bridge, version, case):
    """Enter's code opens the second field (a redraw inside the callback) or
    rebinds the widget (noticed after it returns). Either way the receipt says
    Enter was pressed and warns against resending, keeps masked text private,
    and claims no typing when the field accepted none of it."""
    masked = case.startswith('masked')
    m = synthetic_privacy_model(version, running_bridge, '*' if masked else None)
    _, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    pressed = []

    def enter():
        pressed.append(a.content)
        if case.endswith('rebind'):
            a.value, a.changed = b.value, b.value.set_text
        else:
            draw([b], 'B')
    a.value.enter = enter
    if case == 'width':
        a.pixel_width, a.size = 1, (lambda: (100, 1))
    draw([a, b], 'A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('done', request_id)
    m.ns['_vnf_execute_observation']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    reason = receipt.get('reason') or ''
    assert code == 200 and b_log == [] and not receipt['success'], receipt
    assert 'Enter was pressed' in reason and 'do not resend' in reason, receipt
    assert 'Enter was not pressed' not in reason and 'The text was typed' not in reason
    assert receipt.get('outcome_unconfirmed') is True, receipt
    if case == 'width':
        assert a_log == [] and pressed == ['']
    else:
        assert a_log == ['done'] and pressed == ['done']
    if masked:
        assert 'done' not in reason


@pytest.mark.parametrize('version', SDK)
def test_the_waiting_input_reply_carries_the_enter_warning(running_bridge, version):
    """The agent's own waiting input_text call, end to end: Enter's code opens
    the second field, which receives nothing, and the reply keeps the stable
    reason while showing that Enter ran and the text must not be resent."""
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep
    from credential_helpers import shim_request
    from vnflight.handlers import HandlerContext, handle_tool
    m = synthetic_privacy_model(version, running_bridge, None)
    _, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    a.value.enter = lambda: draw([b], 'B')
    draw([a, b], 'A')
    request_id = m.ns['_vnf_request'].request_id
    ctx = HandlerContext(client=m.peer)
    shown = handle_tool(ctx, 'state', {'format': 'json'})
    assert shown['pending']['id'] == request_id
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(handle_tool, ctx, 'input_text', dict(request_id=request_id, text='done', timeout=5))
        until = monotonic() + 4
        while monotonic() < until:
            code, lease = shim_request(m.peer, 'GET', m.peer._url('/action') + '?request_id=' + request_id)
            if code == 200 and lease.get('action') is not None:
                break
            sleep(.02)
        else:
            pytest.fail('the input never reached the shim')
        assert m.ns['_vnf_publish_polled_action'](m.p.runtime.request_poll_owner, lease['action'], 0)
        m.ns['_vnf_periodic_action_poll']()
        m.ns['_vnf_execute_observation']()
        result = future.result(timeout=6)
    assert a_log == ['done'] and b_log == []
    assert result['reason'] == 'input_cancelled' and result['success'] is False, result
    assert 'Enter was pressed' in result['error'] and 'do not resend' in result['error'], result
    # Enter ran: unconfirmed (CLI exit 3), not a failure or a cancellation.
    assert result['action_outcome'] == 'unconfirmed', result


@pytest.mark.parametrize('version', SDK)
def test_a_resumed_masked_input_keeps_the_enter_warning(running_bridge, version):
    """A new client resumes a saved masked continuation after Enter's code
    opened the next field. This call sends nothing, and it still says the
    previous input reached Enter with its result unconfirmed."""
    import json as json_module
    from vnflight.client import BridgeClient, input_continuation_metadata
    from vnflight.handlers import HandlerContext, handle_tool
    m = synthetic_privacy_model(version, running_bridge, '*')
    _, draw, a, b, a_log, b_log = custom_row_form(m, version, 'dict')
    a.value.enter = lambda: draw([b], 'B')
    draw([a, b], 'A')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('example-answer', request_id)
    saved = json_module.loads(json_module.dumps(input_continuation_metadata(m.peer._pending_input)))
    assert 'example-answer' not in str(saved)
    m.ns['_vnf_execute_observation']()
    peer = BridgeClient(m.peer.bridge_url, credential=m.peer.credential)
    peer._pending_input = saved
    result = handle_tool(HandlerContext(client=peer), 'input_text',
                         dict(text='example-answer', request_id=request_id, wait=False))
    assert a_log == ['example-answer'] and b_log == []
    assert result['reason'] == 'input_continuation_observed' and not result['execution_applied']
    assert result['previous_input_outcome_unconfirmed'] is True, result
    assert 'Enter was pressed on the previous masked input' in result['message'], result
    assert 'do not resend' in result['message'] and 'example-answer' not in str(result), result


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('kind', ['plain', 'owned', 'churn', 'retained', 'store'])
def test_progressive_typing_survives_a_proven_single_field_rebuild(running_bridge, version, kind):
    m = synthetic_privacy_model(version, running_bridge, None)
    player = m.ns['vnf_player']
    player.allow_user_override, player.typing_speed, player.post_typing_delay = True, 10.0, 2.0
    now = [1000.0]
    m.ns['_vnf_time'] = N(time=lambda: now[0])
    m.ns['_vnf_clock'] = lambda: now[0]
    if kind != "plain":
        row, draw, first, _, writes, _ = custom_row_form(m, version, 'owned')
        if kind == 'store':
            # 7.x binds the exact SDK class to the store variable by name.
            cls = type(first.value)
            m.p.runtime.input_discovery_types = {id(cls): (cls, 'VariableInputValue')}
            first.value.variable = 'player_name'
            m.p.renpy.store = N(player_name="")
        draw([first], 'Name')
    else:
        first, writes = m.selected, []
        first.changed = writes.append
        m.refresh()
    request_id = m.ns['_vnf_request'].request_id
    m.accept('xyz', request_id)
    now[0] = 1000.11
    m.ns['_vnf_observation_tick']()
    assert writes == ['x']
    if kind != "plain":
        replacement = row(writes)
        assert replacement.value is not first.value
        if kind == 'store':
            replacement.value.variable = 'player_name'
        if kind == "retained":
            first.value, first.changed = replacement.value, replacement.changed
            replacement = first
        if kind == "churn":
            for _ in range(65):
                draw([row(writes)], 'Name')
        draw([replacement], 'Name')
    else:
        owner = m.p.current.scene_lists.screens['screens', 'form']
        replacement = m.p.Input(dict(default=first.content, editable=True, allow=None, exclude='{}',
                                     length=None, pixel_width=None, mask=None, multiline=False))
        replacement.changed, replacement._location = first.changed, first._location
        owner.child.children[1] = owner.widgets["username"] = replacement
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens', modal=False,
            texts=['Owned privacy form'], _input_widgets=[((1,), replacement)])])
    assert m.ns['_vnf_request'].request_id == request_id
    assert m.p.runtime.input_field_evidence['widget'] is replacement
    for tick in (1000.21, 1000.31):
        now[0] = tick
        m.ns['_vnf_observation_tick']()
    assert writes == ['x', 'xy', 'xyz']
    now[0] = 1003.0
    m.ns['_vnf_observation_tick']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and receipt["success"] and writes == ['x', 'xy', 'xyz'], str(receipt)


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('storage', ['owned', 'attribute', 'tuple-with-state', 'unreadable', 'metadata'])
def test_rebuilt_widget_rebound_to_another_destination_stops_typing(running_bridge, version, storage):
    m = synthetic_privacy_model(version, running_bridge, None)
    player = m.ns['vnf_player']
    player.allow_user_override, player.typing_speed, player.post_typing_delay = True, 10.0, 2.0
    now = [1000.0]
    m.ns['_vnf_time'] = N(time=lambda: now[0])
    m.ns['_vnf_clock'] = lambda: now[0]
    row, draw, first, _, writes, _ = custom_row_form(m, version, storage)
    draw([first], 'Name')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('xyz', request_id)
    now[0] = 1000.11
    m.ns['_vnf_observation_tick']()
    assert writes == ['x']
    other_writes = ['x']
    other = row(other_writes)
    if storage == 'owned':
        replacement = row(writes)
        draw([replacement], 'Name')
        assert m.ns['_vnf_request'].request_id == request_id
        replacement.value, replacement.changed = other.value, other.changed
        draw([replacement], 'Name')
    else:
        draw([other], 'Name')
    now[0] = 1000.31
    m.ns['_vnf_observation_tick']()
    assert writes == ['x'] and other_writes == ['x']
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and receipt["status"] == "cancelled", receipt


@pytest.mark.parametrize('version', ('7.5.2', '8.5.2'))
@pytest.mark.parametrize('during_typing', [False, True])
def test_rebuilt_lambda_delivers_one_answer_across_redraws(running_bridge, version, during_typing):
    m = synthetic_privacy_model(version, running_bridge, None)
    player = m.ns['vnf_player']
    player.allow_user_override, player.typing_speed, player.post_typing_delay = True, 10.0, 2.0
    now = [1000.0]
    m.ns['_vnf_clock'] = lambda: now[0]
    owner = m.p.current.scene_lists.screens['screens', 'form']
    submits = []

    def draw(content):
        widget = m.p.Input(dict(default=content, editable=True, allow=None, exclude='{}',
                               length=None, pixel_width=None, mask=None, multiline=False))
        widget._location = m.selected._location
        widget.changed = lambda text: m.writes.append(text)
        if version == '8.5.2':
            widget.action = lambda: submits.append(True)
        owner.child.children[1] = owner.widgets['username'] = widget
        m.ns['_vnf_refresh_screen_inputs']([dict(_tag='form', _layer='screens', modal=False,
            texts=['Owned privacy form'], _input_widgets=[((1,), widget)])])
        return widget

    first = draw('')
    request_id = m.ns['_vnf_request'].request_id
    m.accept('xy', request_id)
    if during_typing:
        now[0] += 0.11
        m.ns['_vnf_observation_tick']()
        assert m.writes == ['x']
    second = draw(first.content)
    assert first.changed is not second.changed
    assert m.ns['_vnf_request'].request_id == request_id
    now[0] += 4
    m.ns['_vnf_observation_tick']()
    code, receipt = m.peer._get('/input-result', params={'request_id': request_id})
    assert code == 200 and receipt['success'], receipt
    assert m.writes == (['x', 'xy'] if during_typing else ['xy'])
    assert submits == ([True] if version == '8.5.2' else [])
