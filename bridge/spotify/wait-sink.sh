#!/bin/sh
# Waits up to 20 s for the bridge's PipeWire sink "keryx": the receiver is started with --audio-device keryx, and
# the sink is there only while keryx-bridge runs. ExecStartPre of keryx-soloist.service.
i=0
while [ $i -lt 40 ]; do
    pw-cli ls Node 2>/dev/null | grep -q 'node.name = "keryx"' && exit 0
    i=$((i + 1))
    sleep 0.5
done
echo "no PipeWire sink keryx (is keryx-bridge running?)" >&2
exit 1
