import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util

// The four readings side by side, each its own ring: CPU (busy, per-job
// threads), GPU (busy), VRAM and system RAM (per-job share in the job's
// colour, the rest in the level colour), then one
// colour chip per running job. RAM sits beside VRAM because the box froze on
// RAM twice (2026-10-06) while the old bar showed only VRAM.
ColumnLayout {
    id: meters

    property var telemetry: null
    property var memory: null
    property var cpu: null
    property var jobs: []          // running jobs, gpu room first, then cpu room
    property var processList: []
    property bool thermalHold: false
    property var reclaimInfo: null

    readonly property bool dark: Kirigami.Theme.backgroundColor.hslLightness < 0.5
    readonly property real gib: 1073741824
    readonly property real vramUsed: memory && memory.vram_used ? memory.vram_used
                                   : telemetry && telemetry.vram_used ? telemetry.vram_used : 0
    readonly property real vramTotal: memory && memory.vram_total ? memory.vram_total
                                    : telemetry && telemetry.vram_total ? telemetry.vram_total : 0
    readonly property real memTotal: memory && memory.mem_total ? memory.mem_total : 0
    readonly property real memUsed: memTotal && memory.mem_available !== null && memory.mem_available !== undefined
                                    ? memTotal - memory.mem_available : 0
    readonly property real ncpu: cpu && cpu.ncpu ? cpu.ncpu : 16

    function colorOf(i) { return Util.jobColor(i, dark) }
    function vramOf(id) {
        var kib = 0
        for (var i = 0; i < processList.length; i++)
            if (processList[i].job_id === id)
                kib += processList[i].vram_kib || 0
        return kib * 1024
    }
    function seg(fn, total) {
        var out = []
        for (var i = 0; i < jobs.length; i++)
            out.push({ frac: Util.frac(fn(jobs[i]), total), color: colorOf(i) })
        return out
    }
    function num(v, digits, suffix) {
        return v === null || v === undefined ? "?" : v.toFixed(digits) + (suffix || "")
    }

    spacing: Kirigami.Units.smallSpacing

    GridLayout {
        id: grid
        Layout.fillWidth: true
        columns: meters.width >= Kirigami.Units.gridUnit * 17 ? 4 : 2
        columnSpacing: Kirigami.Units.largeSpacing
        rowSpacing: Kirigami.Units.largeSpacing
        uniformCellWidths: true  // equal columns: the label lengths no longer push the rings off an even spacing

        component Meter: ColumnLayout {
            property alias gauge: g
            property string sub: ""
            Layout.fillWidth: true
            Layout.alignment: Qt.AlignTop
            spacing: 0
            // The ring is square and must shrink in a narrow popup. Sizing it from the grid width inside the
            // layout fed back into the grid ("recursive rearrange" warning), so a fixed-height slot holds it
            // and the ring fits itself to the slot outside the layout pass.
            Item {
                Layout.fillWidth: true
                Layout.preferredHeight: Kirigami.Units.gridUnit * 4.5
                Gauge {
                    id: g
                    anchors.centerIn: parent
                    width: Math.min(parent.width, parent.height)
                    height: width
                }
            }
            PlasmaComponents3.Label {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
                text: sub
                font.pointSize: Kirigami.Theme.smallFont.pointSize
                opacity: 0.8
                font.features: { "tnum": 1 }
            }
        }

        Meter {
            gauge.label: "CPU"
            gauge.value: meters.cpu && meters.cpu.busy_percent !== null && meters.cpu.busy_percent !== undefined
                         ? meters.cpu.busy_percent / 100 : 0
            gauge.centerText: Util.formatPercent(meters.cpu ? meters.cpu.busy_percent : null)
            gauge.unitText: meters.cpu && meters.cpu.freq_ghz ? meters.cpu.freq_ghz.toFixed(1) + " GHz" : ""
            gauge.warnAt: 0.85
            gauge.segments: meters.seg(function (j) { return j.cpu ? j.cpu.cores_now : 0 }, meters.ncpu)
            sub: Util.tempPower(meters.cpu ? meters.cpu.tctl_c : null, meters.cpu ? meters.cpu.power_w : null)
        }
        Meter {
            gauge.label: "GPU"
            gauge.value: meters.telemetry && meters.telemetry.busy_percent ? meters.telemetry.busy_percent / 100 : 0
            gauge.centerText: Util.formatPercent(meters.telemetry ? meters.telemetry.busy_percent : null)
            gauge.unitText: "busy"
            gauge.critAt: meters.thermalHold ? 0 : 2
            sub: Util.tempPower(meters.telemetry ? meters.telemetry.temp_c : null,
                                meters.telemetry ? meters.telemetry.power_w : null)
                 + (meters.thermalHold ? " · thermal hold" : "")
        }
        Meter {
            gauge.label: "VRAM"
            gauge.value: Util.frac(meters.vramUsed, meters.vramTotal)
            gauge.centerText: meters.vramTotal ? Util.formatGiB(meters.vramUsed) : "?"
            gauge.unitText: "of " + Util.formatGiB(meters.vramTotal) + " GiB"
            gauge.warnAt: 0.8
            gauge.critAt: 0.95
            gauge.segments: meters.seg(function (j) { return meters.vramOf(j.id) }, meters.vramTotal)
            sub: meters.reclaimInfo && meters.reclaimInfo.active === true ? "reclaiming" : "GPU memory"
        }
        Meter {
            gauge.label: "RAM"
            gauge.value: Util.frac(meters.memUsed, meters.memTotal)
            gauge.centerText: meters.memTotal ? Util.formatGiB(meters.memUsed) : "?"
            gauge.unitText: "of " + Util.formatGiB(meters.memTotal) + " GiB"
            gauge.warnAt: 0.8
            gauge.critAt: 0.92
            gauge.segments: meters.seg(function (j) { return j.cpu && j.cpu.rss_gb ? j.cpu.rss_gb * meters.gib : 0 },
                                       meters.memTotal)
            sub: meters.memory ? "swap " + Util.formatGiB(meters.memory.swap_used) + " · PSI "
                                 + meters.num(meters.memory.psi_some, 0, "%") : "?"
        }
    }

    // one chip per running job, in the colour of its gauge segments
    Flow {
        Layout.fillWidth: true
        spacing: Kirigami.Units.smallSpacing
        visible: meters.jobs.length > 0
        Repeater {
            model: meters.jobs
            delegate: Rectangle {
                required property var modelData
                required property int index
                readonly property color c: meters.colorOf(index)
                readonly property real vram: meters.vramOf(modelData.id)
                width: chipRow.implicitWidth + Kirigami.Units.largeSpacing
                height: chipRow.implicitHeight + Kirigami.Units.smallSpacing
                radius: height / 2
                color: Qt.rgba(c.r, c.g, c.b, 0.16)
                border.color: Qt.rgba(c.r, c.g, c.b, 0.6)
                border.width: 1
                RowLayout {
                    id: chipRow
                    anchors.centerIn: parent
                    spacing: Kirigami.Units.smallSpacing
                    Rectangle { width: 8; height: 8; radius: 4; color: c }
                    PlasmaComponents3.Label {
                        text: modelData.title.length > 28 ? modelData.title.slice(0, 27) + "…" : modelData.title
                        font: Kirigami.Theme.smallFont
                    }
                    PlasmaComponents3.Label {
                        font: Kirigami.Theme.smallFont
                        opacity: 0.75
                        text: (modelData.room === "cpu" ? "cpu · " : "")
                              + (vram > 0 ? Util.formatGiB(vram) + " VRAM · " : "")
                              + (modelData.cpu && modelData.cpu.rss_gb !== null && modelData.cpu.rss_gb !== undefined
                                 ? modelData.cpu.rss_gb.toFixed(1) + " RAM" : "RAM ?")
                              + (modelData.idle_flag ? " · idle" : "")
                    }
                }
            }
        }
    }
}
