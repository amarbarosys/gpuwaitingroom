import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util
import "tokens.js" as Tk

// CPU room header, modelled on btop's CPU box: busy bar, one mini bar per
// thread, clock, Tctl/Tccd (Zen 4 has no per-core sensor), package watts,
// load, RAM against the room budget, the desktop iGPU, and the processes
// using the most CPU (queue jobs named, the rest folded).
ColumnLayout {
    id: cpuSection

    property var cpu: null
    property var jobTitles: ({})
    property bool showAll: false
    property bool toggleOthers: false
    readonly property bool showOthers: showAll !== toggleOthers

    readonly property var perCpu: cpu && cpu.per_cpu ? cpu.per_cpu : []
    readonly property real memUsed: cpu && cpu.mem_total && cpu.mem_available ? cpu.mem_total - cpu.mem_available : 0
    readonly property real memTotal: cpu && cpu.mem_total ? cpu.mem_total : 0
    readonly property var procs: cpu && cpu.processes ? cpu.processes : []
    // a job's processes summed into one row: "cargo build · 6 processes"
    readonly property var managed: {
        var byJob = {}, out = []
        for (var i = 0; i < procs.length; i++) {
            var p = procs[i]
            if (!p.job_id)
                continue
            if (!byJob[p.job_id]) {
                byJob[p.job_id] = { job_id: p.job_id, name: p.name, n: 0, cores: 0, rss: 0 }
                out.push(byJob[p.job_id])
            }
            var g = byJob[p.job_id]
            g.n += 1
            g.cores += p.cores || 0
            g.rss += p.rss || 0
        }
        for (var j = 0; j < out.length; j++)
            if (out[j].n > 1)
                out[j].name = out[j].n + " processes"
        return out
    }
    readonly property var others: procs.filter(function (p) { return !p.job_id })

    function _num(v, digits, suffix) {
        return v === null || v === undefined ? "?" : v.toFixed(digits) + suffix
    }
    function _cores(list) {
        var c = 0
        for (var i = 0; i < list.length; i++)
            c += list[i].cores || 0
        return Number(c).toFixed(1)
    }

    spacing: Kirigami.Units.smallSpacing

    component Bar: Rectangle {
        property real frac: 0
        property real warnAt: 2   // > 1: never; thresholds match the rings
        property real critAt: 2
        property color fill: Util.levelColor(frac, warnAt, critAt, Tk.pick(Kirigami.Theme.backgroundColor))
        Layout.fillWidth: true
        Layout.preferredHeight: Math.round(Kirigami.Units.gridUnit * 0.75)
        color: Qt.rgba(Kirigami.Theme.textColor.r, Kirigami.Theme.textColor.g, Kirigami.Theme.textColor.b, 0.12)
        radius: 3
        Rectangle {
            anchors.left: parent.left
            anchors.top: parent.top
            anchors.bottom: parent.bottom
            width: parent.width * Math.max(0, Math.min(1, parent.frac))
            color: parent.fill
            radius: 3
        }
    }

    SectionTitle {
        text: "CPU"
        count: cpuSection.cpu !== null && cpuSection.cpu.hold && cpuSection.cpu.hold.active === true
               ? "held: " + cpuSection.cpu.hold.reason : ""
    }

    PlasmaComponents3.Label {
        visible: cpuSection.cpu === null
        text: "no CPU data (daemon older than v0.3.0?)"
        opacity: 0.7
    }

    Bar {
        visible: cpuSection.cpu !== null
        frac: cpuSection.cpu && cpuSection.cpu.busy_percent ? cpuSection.cpu.busy_percent / 100 : 0
        warnAt: 0.85
    }

    // one bar per thread, filled from the bottom
    RowLayout {
        visible: cpuSection.perCpu.length > 0
        Layout.fillWidth: true
        Layout.preferredHeight: Kirigami.Units.gridUnit * 1.5
        spacing: 2
        Repeater {
            model: cpuSection.perCpu
            delegate: Rectangle {
                required property var modelData
                Layout.fillWidth: true
                Layout.fillHeight: true
                color: Qt.rgba(Kirigami.Theme.textColor.r, Kirigami.Theme.textColor.g, Kirigami.Theme.textColor.b, 0.12)
                radius: 2
                Rectangle {
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.bottom: parent.bottom
                    height: parent.height * Math.max(0, Math.min(1, (modelData || 0) / 100))
                    radius: 2
                    color: Util.levelColor((modelData || 0) / 100, 0.85, 2, Tk.pick(Kirigami.Theme.backgroundColor))
                }
            }
        }
    }

    PlasmaComponents3.Label {
        visible: cpuSection.cpu !== null
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: !cpuSection.cpu ? "" :
              "busy " + Util.formatPercent(cpuSection.cpu.busy_percent)
              + " · " + cpuSection._num(cpuSection.cpu.freq_ghz, 2, " GHz")
              + " · Tctl " + Util.formatTemp(cpuSection.cpu.tctl_c)
              + (cpuSection.cpu.tccd_c && cpuSection.cpu.tccd_c.length ? " · Tccd " + cpuSection.cpu.tccd_c.map(Util.formatTemp).join(" ") : "")
              + " · " + Util.formatPower(cpuSection.cpu.power_w)
              + " · load " + (cpuSection.cpu.load ? cpuSection.cpu.load.map(function (x) { return x.toFixed(1) }).join(" ") : "?")
    }

    Bar {
        visible: cpuSection.memTotal > 0
        Layout.preferredHeight: Math.round(Kirigami.Units.gridUnit / 2)
        frac: cpuSection.memTotal > 0 ? cpuSection.memUsed / cpuSection.memTotal : 0
        warnAt: 0.8
        critAt: 0.92
    }
    PlasmaComponents3.Label {
        visible: cpuSection.memTotal > 0
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: !cpuSection.cpu ? "" :
              "RAM " + Util.formatGiB(cpuSection.memUsed) + " / " + Util.formatGiB(cpuSection.memTotal) + " GiB"
              + " · room " + cpuSection.cpu.declared_cores + "/" + cpuSection.cpu.budget_cores + " threads, "
              + cpuSection.cpu.declared_mem_gb + "/" + cpuSection.cpu.budget_mem_gb + " GB declared"
    }

    PlasmaComponents3.Label {
        visible: cpuSection.cpu !== null && !!cpuSection.cpu.igpu
        Layout.fillWidth: true
        opacity: 0.7
        font: Kirigami.Theme.smallFont
        text: !cpuSection.cpu || !cpuSection.cpu.igpu ? "" :
              "desktop iGPU " + Util.formatPercent(cpuSection.cpu.igpu.busy_percent) + " busy · "
              + Util.formatGiB(cpuSection.cpu.igpu.vram_used) + " / " + Util.formatGiB(cpuSection.cpu.igpu.vram_total) + " GiB"
    }

    component ProcRow: RowLayout {
        required property var modelData
        Layout.fillWidth: true
        Layout.leftMargin: Kirigami.Units.gridUnit
        PlasmaComponents3.Label {
            Layout.fillWidth: true
            Layout.preferredWidth: 1
            elide: Text.ElideRight
            maximumLineCount: 1
            text: modelData.name + (modelData.job_id && cpuSection.jobTitles[modelData.job_id]
                                    ? " · " + cpuSection.jobTitles[modelData.job_id] : "")
        }
        PlasmaComponents3.Label {
            text: Math.round((modelData.cores || 0) * 100) + "% · " + Util.formatGiB(modelData.rss) + " GiB"
            opacity: 0.8
            font.features: { "tnum": 1 }
        }
    }

    Repeater {
        model: cpuSection.managed
        delegate: ProcRow {}
    }
    PlasmaComponents3.Label {
        visible: cpuSection.others.length > 0
        Layout.fillWidth: true
        Layout.minimumHeight: Kirigami.Units.gridUnit * 1.8
        verticalAlignment: Text.AlignVCenter
        opacity: foldHover.hovered ? 1 : 0.8
        Behavior on opacity { NumberAnimation { duration: Kirigami.Units.shortDuration } }
        color: Kirigami.Theme.neutralTextColor
        text: (cpuSection.showOthers ? "▾ " : "▸ ") + "Outside the queue: " + cpuSection.others.length
              + " busy processes, " + cpuSection._cores(cpuSection.others) + " threads"
        HoverHandler { id: foldHover; cursorShape: Qt.PointingHandCursor }
        TapHandler { onTapped: cpuSection.toggleOthers = !cpuSection.toggleOthers }
    }
    Reveal {
        open: cpuSection.showOthers
        spacing: 0
        Repeater {
            model: cpuSection.others
            delegate: ProcRow {}
        }
    }
}
