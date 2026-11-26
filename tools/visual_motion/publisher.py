"""Owned-fixture mailbox only. No game API access on this background worker.

The host selects completed capture files and atomically writes one numbered batch.
The worker feeds the existing screenshot lane one acknowledged frame at a time.
This is test plumbing, not a production motion queue or an untrusted-file API.
"""
import json
import os
import threading


class FixturePublisher(object):
    def __init__(self, directory, send):
        self.directory, self.send = directory, send
        self.context = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run)
        self.thread.daemon = True

    def observe(self, context):
        # Engine thread replaces a primitive snapshot; worker never inspects it.
        self.context = (context['shim_instance'], context['timeline_serial'],
                        context.get('input_masked') is not False)

    def publish(self, event):
        identity = (event['_shim_instance'], event['visual']['timeline_serial'], False)
        if self.context != identity:
            return 'boundary_discarded'
        payload = dict(event)
        # Let the real transport allocate its source and sequence. The recorded
        # runtime was checked above; the bridge also filters old timeline frames.
        payload.pop('_source_id', None)
        payload.pop('_shim_instance', None)
        return self.send(payload)

    def run(self):
        number = 1
        while not self.stop.is_set():
            path = os.path.join(self.directory, 'batch-%04d.json' % number)
            if not os.path.exists(path):
                self.stop.wait(.1)
                continue
            results = []
            try:
                with open(path) as stream:
                    events = json.load(stream)
                for event in events:
                    if self.stop.is_set():
                        break
                    results.append(self.publish(event))
                result = dict(results=results, complete=len(results) == len(events))
            except Exception as exc:
                result = dict(error=type(exc).__name__, results=results, complete=False)
            target = path + '.ack'
            with open(target + '.tmp', 'w') as stream:
                json.dump(result, stream)
            os.rename(target + '.tmp', target)
            if not result['complete']:
                return  # Never guess whether an unsuccessful send reached the bridge.
            number += 1
