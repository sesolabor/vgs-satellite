from multiprocessing import Pipe, Queue
from queue import Empty

import pytest
from tornado.httpclient import HTTPClient

from satellite.proxy import ProxyMode, commands, events
from satellite.proxy.process import ProxyProcess


def test_start_stop(free_port):
    client_channel, proxy_channel = Pipe()
    event_queue = Queue()
    process = ProxyProcess(
        mode=ProxyMode.FORWARD,
        port=free_port,
        event_queue=event_queue,
        cmd_channel=proxy_channel,
    )
    process.start()

    try:
        process.wait_proxy_started(5)
        client_channel.send(commands.StopCommand())
        process.join(5)
        assert not process.is_alive()
    finally:
        if process.is_alive():
            process.kill()
            process.join()


@pytest.mark.parametrize('public', [False, True])
def test_public_mode_keeps_nothing(free_port, listening_addresses, public):
    client_channel, proxy_channel = Pipe()
    event_queue = Queue()
    process = ProxyProcess(
        mode=ProxyMode.REVERSE,
        port=free_port,
        event_queue=event_queue,
        cmd_channel=proxy_channel,
        public=public,
    )
    process.start()

    try:
        process.wait_proxy_started(5)
        HTTPClient().fetch(
            f'http://127.0.0.1:{free_port}/path?value=1',
            raise_error=False,
        )
        client_channel.send(commands.GetFlowsCommand())
        flows = client_channel.recv()
        addresses = listening_addresses(free_port)
        client_channel.send(commands.StopCommand())
        process.join(5)
    finally:
        if process.is_alive():
            process.kill()
            process.join()

    event_types = set()
    while True:
        try:
            event_types.add(type(event_queue.get(timeout=1)))
        except Empty:
            break

    kept = not public
    assert bool(flows) == kept
    assert (events.FlowAddEvent in event_types) == kept
    assert (events.AuditLogEvent in event_types) == kept
    all_interfaces = {'00000000', '00000000000000000000000000000000'}
    assert bool(addresses & all_interfaces) == kept
    assert public == ('0100007F' in addresses)
