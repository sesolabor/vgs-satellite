import threading
from datetime import datetime

from freezegun import freeze_time
from sqlalchemy import event
from sqlalchemy.orm.session import Session

from satellite.db import get_session
from satellite.routes import manager as route_manager
from ..factories import RouteFactory, RuleEntryFactory


def _route_data(route_id: str, filter_ids=()) -> dict:
    route = RouteFactory.stub(id=route_id).__dict__
    del route['position']
    route['rule_entries_list'] = [
        RuleEntryFactory.stub(id=filter_id).__dict__ for filter_id in filter_ids
    ]
    return route


def _ids(items) -> list:
    return [item.id for item in items]


def test_replace():
    old_route = RouteFactory()
    assert route_manager.get(old_route.id) is not None
    new_route = RouteFactory.stub()
    route_manager.replace([new_route.__dict__])
    assert route_manager.get(old_route.id) is None
    assert route_manager.get(new_route.id) is not None


@freeze_time('2020-11-11')
def test_routes_keep_their_order():
    # Created in the same instant, and in an order other than by ID.
    route_manager.replace([_route_data(id) for id in ['route-b', 'route-a', 'route-c']])
    assert _ids(route_manager.get_all()) == ['route-b', 'route-a', 'route-c']

    route_manager.update('route-b', {'host_endpoint': r'example\.com'})
    route_manager.update('route-a', {'host_endpoint': r'example\.com'})
    get_session().expire_all()
    assert _ids(route_manager.get_all()) == ['route-b', 'route-a', 'route-c']

    route_manager.create(_route_data('route-0'))
    assert _ids(route_manager.get_all()) == [
        'route-b',
        'route-a',
        'route-c',
        'route-0',
    ]


@freeze_time('2020-11-11')
def test_filters_keep_the_order_they_were_saved_in():
    route_manager.replace([_route_data('route', ['filter-b', 'filter-a', 'filter-c'])])
    get_session().expire_all()
    route = route_manager.get('route')
    assert _ids(route.rule_entries_list) == ['filter-b', 'filter-a', 'filter-c']

    route_manager.update(
        'route',
        {
            'rule_entries_list': [
                {'id': 'filter-c'},
                {'id': 'filter-b', 'targets': ['body']},
                RuleEntryFactory.stub(id='filter-d').__dict__,
            ]
        },
    )
    get_session().expire_all()
    assert _ids(route_manager.get('route').rule_entries_list) == [
        'filter-c',
        'filter-b',
        'filter-d',
    ]


def _store(rows: dict):
    """Overwrites rows' position and creation time, by ID."""
    session = get_session()
    session.commit()
    for row_id, (position, created_at) in rows.items():
        table = 'rule_entries' if row_id.startswith('filter') else 'rule_chains'
        session.execute(
            f'UPDATE {table} SET position = :position, created_at = :created_at '
            'WHERE id = :id',
            {'id': row_id, 'position': position, 'created_at': created_at},
        )
    session.commit()
    session.expire_all()


EARLIER, LATER = datetime(2020, 11, 11), datetime(2020, 11, 12)


def test_rows_with_the_same_position_keep_the_order_they_were_created_in():
    # Two instances creating routes, or editing one route, at once can store
    # this. The IDs sort the other way.
    route_manager.replace(
        [_route_data('route-z', ['filter-z', 'filter-a']), _route_data('route-a')]
    )
    _store(
        {
            'route-z': (0, EARLIER),
            'route-a': (0, LATER),
            'filter-z': (0, EARLIER),
            'filter-a': (0, LATER),
        }
    )

    routes = route_manager.get_all()

    assert _ids(routes) == ['route-z', 'route-a']
    assert _ids(routes[0].rule_entries_list) == ['filter-z', 'filter-a']


def test_rows_without_a_position_go_last_in_the_order_they_were_created_in():
    # An instance running a version from before positions stores none.
    route_manager.replace(
        [
            _route_data('route-m', ['filter-m', 'filter-z', 'filter-a']),
            _route_data('route-z'),
            _route_data('route-a'),
        ]
    )
    _store(
        {
            'route-m': (0, LATER),
            'route-z': (None, EARLIER),
            'route-a': (None, LATER),
            'filter-m': (0, LATER),
            'filter-z': (None, EARLIER),
            'filter-a': (None, LATER),
        }
    )

    routes = route_manager.get_all()

    assert _ids(routes) == ['route-m', 'route-z', 'route-a']
    assert _ids(routes[0].rule_entries_list) == ['filter-m', 'filter-z', 'filter-a']


def test_routes_created_at_once_get_their_own_positions():
    route_manager.replace([_route_data('route-0')])
    get_session().commit()
    first_flushed = threading.Event()
    release_first = threading.Event()

    def pause_first(session, flush_context):
        # The first route is inserted but not committed yet.
        if threading.current_thread().name == 'first':
            first_flushed.set()
            release_first.wait(10)

    def create(route_id):
        try:
            route_manager.create(_route_data(route_id))
        finally:
            get_session().close()

    first = threading.Thread(target=create, args=['route-1'], name='first')
    second = threading.Thread(target=create, args=['route-2'], name='second')
    event.listen(Session, 'after_flush', pause_first)
    try:
        first.start()
        assert first_flushed.wait(10)
        second.start()
        second.join(1)
        release_first.set()
        first.join(10)
        second.join(10)
    finally:
        event.remove(Session, 'after_flush', pause_first)
    get_session().expire_all()

    positions = {route.id: route.position for route in route_manager.get_all()}

    assert positions == {'route-0': 0, 'route-1': 1, 'route-2': 2}
