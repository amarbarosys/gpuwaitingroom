import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.plasma.plasma5support as P5Support
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3

// Last 24 h of failed/cancelled jobs, from the daemon's socket API
// (`gpu-wait stats --json`), refreshed every 30 s. A failing call shows the
// error text instead of stale numbers.
ColumnLayout {
    id: wasteSection

    property string gpuWait: "$HOME/.local/bin/gpu-wait"
    property var stats: null
    property string error: ""

    readonly property string _cmd: gpuWait + " stats --days 1 --limit 0 --json"

    spacing: Kirigami.Units.smallSpacing

    P5Support.DataSource {
        engine: "executable"
        connectedSources: [wasteSection._cmd]
        interval: 30000
        onNewData: function (sourceName, data) {
            if (data["exit code"] !== 0) {
                wasteSection.error = (data.stderr || "gpu-wait stats failed").trim()
                wasteSection.stats = null
                return
            }
            try {
                wasteSection.stats = JSON.parse(data.stdout)
                wasteSection.error = ""
            } catch (e) {
                wasteSection.error = "bad stats JSON: " + e
                wasteSection.stats = null
            }
        }
    }

    function _mins(s) {
        return s === null || s === undefined ? "-" : (s / 60).toFixed(1)
    }

    SectionTitle { text: "Last 24 h" }

    PlasmaComponents3.Label {
        visible: wasteSection.error !== ""
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: wasteSection.error
        color: Kirigami.Theme.negativeTextColor
    }

    PlasmaComponents3.Label {
        visible: wasteSection.stats !== null
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: wasteSection.stats
              ? wasteSection.stats.jobs + " jobs · " + wasteSection.stats.failed + " failed · "
                + wasteSection.stats.cancelled + " cancelled · "
                + wasteSection._mins(wasteSection.stats.lost_s) + " GPU-min lost"
              : ""
        color: wasteSection.stats && wasteSection.stats.lost_s > 0 ? Kirigami.Theme.neutralTextColor : Kirigami.Theme.textColor
    }

    Repeater {
        model: wasteSection.stats ? wasteSection.stats.recent_lost : []
        delegate: RowLayout {
            Layout.fillWidth: true
            required property var modelData

            PlasmaComponents3.Label {
                Layout.fillWidth: true
                Layout.preferredWidth: 1  // elide instead of widening the popup
                elide: Text.ElideMiddle
                text: modelData.cmd ? modelData.cmd.replace(/\s+/g, " ") : modelData.id
            }
            PlasmaComponents3.Label {
                text: modelData.cause + (modelData.exit_code !== null && modelData.cause !== "cancelled" && modelData.cause !== "timeout" ? " " + modelData.exit_code : "")
                color: Kirigami.Theme.negativeTextColor
            }
            PlasmaComponents3.Label {
                text: wasteSection._mins(modelData.wall_s) + " min"
                opacity: 0.7
                font.features: { "tnum": 1 }
            }
        }
    }
}
