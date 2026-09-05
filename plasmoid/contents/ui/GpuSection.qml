import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.plasma.core as PlasmaCore
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util

ColumnLayout {
    id: gpuSection

    property var telemetry: null
    property real baselineBytes: 0
    property var reclaimInfo: null
    property bool thermalHold: false

    readonly property real vramUsed: telemetry && telemetry.vram_used !== null && telemetry.vram_used !== undefined ? telemetry.vram_used : 0
    readonly property real vramTotal: telemetry && telemetry.vram_total ? telemetry.vram_total : 0
    // vram_used may exceed vram_total slightly (tolerance rule); clamp the
    // filled bar but keep the raw numbers in the text line below
    readonly property real usedFraction: vramTotal > 0 ? Math.min(vramUsed / vramTotal, 1.0) : 0
    readonly property real baselineFraction: vramTotal > 0 ? Math.min(baselineBytes / vramTotal, 1.0) : 0

    spacing: Kirigami.Units.smallSpacing

    PlasmaComponents3.Label {
        text: "GPU"
        font.bold: true
    }

    Item {
        Layout.fillWidth: true
        Layout.preferredHeight: Kirigami.Units.gridUnit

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
                width: parent.width * gpuSection.usedFraction
                color: gpuSection.thermalHold ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.highlightColor
                radius: 2
            }

            Rectangle {
                visible: gpuSection.baselineBytes > 0
                x: parent.width * gpuSection.baselineFraction
                anchors.top: parent.top
                anchors.bottom: parent.bottom
                width: 1
                color: Kirigami.Theme.textColor
                opacity: 0.6
            }
        }
    }

    PlasmaComponents3.Label {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: (gpuSection.vramTotal > 0
               ? Util.formatGiB(gpuSection.vramUsed) + " / " + Util.formatGiB(gpuSection.vramTotal) + " GiB"
               : "VRAM ?")
              + " · busy " + (gpuSection.telemetry && gpuSection.telemetry.busy_percent !== null && gpuSection.telemetry.busy_percent !== undefined
                                    ? Util.formatPercent(gpuSection.telemetry.busy_percent) : "?")
              + " · " + (gpuSection.telemetry && gpuSection.telemetry.temp_c !== null && gpuSection.telemetry.temp_c !== undefined
                              ? Util.formatTemp(gpuSection.telemetry.temp_c) : "temp ?")
              + " · " + (gpuSection.telemetry && gpuSection.telemetry.power_w !== null && gpuSection.telemetry.power_w !== undefined
                              ? Util.formatPower(gpuSection.telemetry.power_w) : "power ?")
    }

    RowLayout {
        visible: (gpuSection.reclaimInfo && gpuSection.reclaimInfo.active === true) || gpuSection.thermalHold
        spacing: Kirigami.Units.smallSpacing

        PlasmaComponents3.Label {
            visible: gpuSection.reclaimInfo && gpuSection.reclaimInfo.active === true
            text: "reclaiming"
            color: Kirigami.Theme.negativeTextColor
        }
        PlasmaComponents3.Label {
            visible: gpuSection.thermalHold
            text: "thermal hold"
            color: Kirigami.Theme.negativeTextColor
        }
    }
}
