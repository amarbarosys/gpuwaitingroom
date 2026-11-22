import QtQuick 2.15
import org.kde.plasma.plasma5support as P5Support

// Polls the daemon's state.json every intervalMs via the "executable" data
// engine (Qt 6 QML blocks XMLHttpRequest on file:// URLs). The file is
// rewritten atomically (tmp + rename) every 2 s but may be absent right after
// boot; a couple of misses in a row is normal and is not surfaced as an error.
Item {
    id: root

    property string path
    property int intervalMs: 2000
    property var snapshot: null
    property bool available: false

    property int _failCount: 0
    readonly property int failures: _failCount
    // wall clock in seconds at the last poll, to judge snapshot.ts freshness
    property real now: Date.now() / 1000

    readonly property string _cmd: "cat " + root.path

    P5Support.DataSource {
        id: source
        engine: "executable"
        connectedSources: [root._cmd]
        interval: root.intervalMs
        onNewData: function (sourceName, data) {
            root.now = Date.now() / 1000
            if (data["exit code"] !== 0) {
                root._onFailure()
                return
            }
            try {
                root.snapshot = JSON.parse(data.stdout)
                root.available = true
                root._failCount = 0
            } catch (e) {
                root._onFailure()
            }
        }
    }

    function _onFailure() {
        root._failCount += 1
        if (root._failCount > 2)
            root.available = false
    }
}
