import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util

PlasmoidItem {
    id: root

    // Locked path from the daemon contract; $XDG_RUNTIME_DIR is /run/user/1000
    // on this machine (single-user), so it is hardcoded rather than resolved
    // at runtime (QML/JS has no portable env-var access without extra imports).
    readonly property url stateUrl: "file:///run/user/1000/gpu-waiting-room/state.json"

    readonly property var stateData: reader.available ? reader.state : null
    readonly property var telemetry: stateData ? stateData.telemetry : null
    readonly property var runningJob: stateData ? stateData.running : null
    readonly property var queueList: stateData && stateData.queue ? stateData.queue : []
    readonly property var processList: stateData && stateData.processes ? stateData.processes : []
    readonly property var reclaimInfo: stateData ? stateData.reclaim : null
    readonly property bool thermalHold: stateData ? (stateData.thermal_hold === true) : false
    readonly property real baselineBytes: stateData && stateData.baseline_bytes ? stateData.baseline_bytes : 0
    readonly property int queueDepth: queueList.length

    readonly property real vramUsed: telemetry && telemetry.vram_used !== null && telemetry.vram_used !== undefined ? telemetry.vram_used : 0
    readonly property real vramTotal: telemetry && telemetry.vram_total ? telemetry.vram_total : 0
    readonly property real usedFraction: vramTotal > 0 ? Math.min(vramUsed / vramTotal, 1.0) : 0
    readonly property real baselineFraction: vramTotal > 0 ? Math.min(baselineBytes / vramTotal, 1.0) : 0

    readonly property string tooltipSubText: {
        if (!stateData || !telemetry)
            return "no data yet"
        var temp = telemetry.temp_c !== null && telemetry.temp_c !== undefined ? Util.formatTemp(telemetry.temp_c) : "temp ?"
        var power = telemetry.power_w !== null && telemetry.power_w !== undefined ? Util.formatPower(telemetry.power_w) : "power ?"
        return temp + " · " + power
    }

    Plasmoid.status: (thermalHold || (reclaimInfo && reclaimInfo.active === true)) ? PlasmaCore.Types.NeedsAttentionStatus : PlasmaCore.Types.PassiveStatus

    StateReader {
        id: reader
        source: root.stateUrl
        intervalMs: 2000
    }

    compactRepresentation: PlasmaCore.ToolTipArea {
        id: compactRoot
        Layout.minimumWidth: Kirigami.Units.gridUnit * 6
        Layout.minimumHeight: Kirigami.Units.iconSizes.small
        Layout.fillHeight: true

        mainText: "GPU Waiting Room"
        subText: root.tooltipSubText

        MouseArea {
            anchors.fill: parent
            onClicked: root.expanded = !root.expanded
        }

        RowLayout {
            anchors.fill: parent
            anchors.margins: 2
            spacing: Kirigami.Units.smallSpacing

            Item {
                Layout.preferredWidth: Kirigami.Units.gridUnit * 3
                Layout.fillHeight: true

                Rectangle {
                    anchors.fill: parent
                    color: "transparent"
                    border.color: Kirigami.Theme.textColor
                    border.width: 1
                    radius: 2

                    Rectangle {
                        anchors.left: parent.left
                        anchors.top: parent.top
                        anchors.bottom: parent.bottom
                        width: parent.width * root.usedFraction
                        color: root.thermalHold ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.highlightColor
                        radius: 2
                    }

                    Rectangle {
                        visible: root.baselineBytes > 0
                        x: parent.width * root.baselineFraction
                        anchors.top: parent.top
                        anchors.bottom: parent.bottom
                        width: 1
                        color: Kirigami.Theme.textColor
                        opacity: 0.6
                    }
                }
            }

            PlasmaComponents3.Label {
                visible: root.telemetry !== null
                text: (root.telemetry && root.telemetry.busy_percent !== null && root.telemetry.busy_percent !== undefined
                            ? Util.formatPercent(root.telemetry.busy_percent) : "?")
                      + " " + (root.telemetry && root.telemetry.temp_c !== null && root.telemetry.temp_c !== undefined
                                    ? Util.formatTemp(root.telemetry.temp_c) : "?")
            }

            PlasmaComponents3.Label {
                visible: root.queueDepth > 0
                text: root.queueDepth
                color: Kirigami.Theme.highlightColor
                font.bold: true
            }
        }
    }

    fullRepresentation: Item {
        Layout.minimumWidth: Kirigami.Units.gridUnit * 20
        Layout.minimumHeight: Kirigami.Units.gridUnit * 18
        Layout.preferredWidth: Kirigami.Units.gridUnit * 22
        Layout.preferredHeight: Kirigami.Units.gridUnit * 26

        PlasmaComponents3.ScrollView {
            anchors.fill: parent
            anchors.margins: Kirigami.Units.smallSpacing

            ColumnLayout {
                width: parent.width
                spacing: Kirigami.Units.largeSpacing

                GpuSection {
                    Layout.fillWidth: true
                    telemetry: root.telemetry
                    baselineBytes: root.baselineBytes
                    reclaimInfo: root.reclaimInfo
                    thermalHold: root.thermalHold
                }

                ProcessesSection {
                    Layout.fillWidth: true
                    processList: root.processList
                }

                QueueSection {
                    Layout.fillWidth: true
                    runningJob: root.runningJob
                    queueList: root.queueList
                }
            }
        }
    }
}
