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
    property var state: null
    property bool available: false

    property int _failCount: 0

    readonly property string _cmd: "cat " + root.path

    P5Support.DataSource {
        id: source
        engine: "executable"
        connectedSources: [root._cmd]
        interval: root.intervalMs
        onNewData: function (sourceName, data) {
            if (data["exit code"] !== 0) {
                root._onFailure()
                return
            }
            try {
                root.state = JSON.parse(data.stdout)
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
