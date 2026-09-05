import QtQuick 2.15

// Polls the daemon's state.json over file:// via XMLHttpRequest (no fetch(),
// per spec) and exposes the last successfully parsed object. The file is
// rewritten atomically (tmp + rename) every 2s but may still be briefly
// absent or empty right after boot; that is treated as "no data yet", not
// an error, and failures never spam (no console output on transient misses).
Item {
    id: root

    property url source
    property int intervalMs: 2000
    property var state: null
    property bool available: false

    property int _failCount: 0

    function poll() {
        var xhr = new XMLHttpRequest()
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== XMLHttpRequest.DONE)
                return
            if (xhr.status !== 200 && xhr.status !== 0) {
                _onFailure()
                return
            }
            try {
                var parsed = JSON.parse(xhr.responseText)
                root.state = parsed
                root.available = true
                root._failCount = 0
            } catch (e) {
                _onFailure()
            }
        }
        try {
            xhr.open("GET", root.source)
            xhr.send()
        } catch (e) {
            _onFailure()
        }
    }

    function _onFailure() {
        root._failCount += 1
        // a couple of misses in a row (mid-write, not-yet-created) is normal;
        // only then does the widget fall back to its empty state
        if (root._failCount > 2)
            root.available = false
    }

    Timer {
        interval: root.intervalMs
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.poll()
    }
}
