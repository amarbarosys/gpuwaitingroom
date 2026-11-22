import QtQuick 2.15
import org.kde.plasma.plasma5support as P5Support

// Tails the daemon's alerts.log (one JSON line per fired alert:
// {t, job, cond, urgent, title, body}) via the "executable" data engine, the
// same way StateReader reads state.json. `entries` is newest first. A missing
// file is normal until the first alert fires and yields an empty list.
Item {
    id: root

    property int intervalMs: 5000
    property int maxEntries: 20
    property var entries: []

    readonly property string _cmd: "tail -n " + root.maxEntries + " \"$HOME/.local/state/gpuwaitingroom/alerts.log\" 2>/dev/null"

    P5Support.DataSource {
        id: source
        engine: "executable"
        connectedSources: [root._cmd]
        interval: root.intervalMs
        onNewData: function (sourceName, data) {
            var out = []
            var lines = String(data.stdout || "").split("\n")
            for (var i = lines.length - 1; i >= 0; i--) {
                if (!lines[i])
                    continue
                try {
                    var e = JSON.parse(lines[i])
                    if (e && e.title)
                        out.push(e)
                } catch (err) { /* a half-written last line: skip it */ }
            }
            root.entries = out
        }
    }
}
