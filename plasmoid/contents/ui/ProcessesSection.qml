import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util

// Processes holding VRAM. Queue-managed ones are listed with their job's
// title; desktop and unmanaged ones fold into one line each, click to show.
ColumnLayout {
    id: procSection

    property var processList: []
    property var jobTitles: ({})  // job id -> title

    readonly property var managed: _pick(function (p) { return p.managed === true })
    readonly property var desktop: _pick(function (p) { return p.managed !== true && p.klass === "desktop" })
    readonly property var unmanaged: _pick(function (p) { return p.managed !== true && p.klass !== "desktop" })
    property bool showAll: false
    property bool toggleDesktop: false
    property bool toggleUnmanaged: false
    readonly property bool showDesktop: showAll !== toggleDesktop
    readonly property bool showUnmanaged: showAll !== toggleUnmanaged

    function _pick(pred) {
        var out = processList.filter(pred)
        out.sort(function (a, b) { return (b.vram_kib || 0) - (a.vram_kib || 0) })
        return out
    }
    function _gib(list) {
        var kib = 0
        for (var i = 0; i < list.length; i++)
            kib += list[i].vram_kib || 0
        return Util.formatGiB(kib * 1024)
    }

    spacing: Kirigami.Units.smallSpacing

    SectionTitle { text: "Processes" }

    PlasmaComponents3.Label {
        visible: procSection.processList.length === 0
        text: "no GPU processes"
        opacity: 0.7
    }

    component ProcRow: RowLayout {
        required property var modelData
        Layout.fillWidth: true
        Layout.leftMargin: Kirigami.Units.gridUnit

        PlasmaComponents3.Label {
            Layout.fillWidth: true
            Layout.preferredWidth: 1  // elide instead of widening the popup
            elide: Text.ElideRight
            maximumLineCount: 1
            text: (modelData.name ? modelData.name : "?")
                  + (modelData.job_id && procSection.jobTitles[modelData.job_id]
                     ? " · " + procSection.jobTitles[modelData.job_id] : "")
        }
        PlasmaComponents3.Label {
            text: Util.formatGiB(modelData.vram_kib ? modelData.vram_kib * 1024 : 0) + " GiB"
                  + (modelData.gtt_kib > 0 ? " +" + Util.formatGiB(modelData.gtt_kib * 1024) + " GTT" : "")
            opacity: 0.8
            font.features: { "tnum": 1 }
        }
    }

    component FoldLine: PlasmaComponents3.Label {
        property bool open: false
        signal toggled()
        Layout.fillWidth: true
        Layout.minimumHeight: Kirigami.Units.gridUnit * 1.8
        verticalAlignment: Text.AlignVCenter
        opacity: hover.hovered ? 1 : 0.8
        Behavior on opacity { NumberAnimation { duration: Kirigami.Units.shortDuration } }
        HoverHandler { id: hover; cursorShape: Qt.PointingHandCursor }
        TapHandler { onTapped: parent.toggled() }
    }

    Repeater {
        model: procSection.managed
        delegate: ProcRow {}
    }

    FoldLine {
        visible: procSection.desktop.length > 0
        text: (procSection.showDesktop ? "▾ " : "▸ ") + "Desktop: " + procSection.desktop.length
              + " processes, " + procSection._gib(procSection.desktop) + " GiB"
        onToggled: procSection.toggleDesktop = !procSection.toggleDesktop
    }
    Reveal {
        open: procSection.showDesktop
        spacing: 0
        Repeater {
            model: procSection.desktop
            delegate: ProcRow {}
        }
    }

    FoldLine {
        visible: procSection.unmanaged.length > 0
        text: (procSection.showUnmanaged ? "▾ " : "▸ ") + "Outside the queue: " + procSection.unmanaged.length
              + " processes, " + procSection._gib(procSection.unmanaged) + " GiB"
        color: Kirigami.Theme.neutralTextColor
        onToggled: procSection.toggleUnmanaged = !procSection.toggleUnmanaged
    }
    Reveal {
        open: procSection.showUnmanaged
        spacing: 0
        Repeater {
            model: procSection.unmanaged
            delegate: ProcRow {}
        }
    }
}
