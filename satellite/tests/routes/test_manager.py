from freezegun import freeze_time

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


def test_filters_with_the_same_position_keep_their_order():
    # Two instances editing one route at once can store this.
    route_manager.replace([_route_data('route', ['filter-z', 'filter-a'])])
    session = get_session()
    session.commit()
    session.execute("UPDATE rule_entries SET position = 0 WHERE route_id = 'route'")
    session.execute("UPDATE rule_entries SET targets = '[]' WHERE id = 'filter-a'")
    session.commit()
    session.expire_all()

    filters = route_manager.get('route').rule_entries_list

    assert _ids(filters) == ['filter-a', 'filter-z']
