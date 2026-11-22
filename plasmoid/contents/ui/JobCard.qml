import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.plasma.plasma5support as P5Support
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util
import "tokens.js" as Tk

// One queued or running job on its own surface: title and clock, where it
// came from, a progress bar while it runs. Click to fold open the full
// command, cwd, pane and a cancel button. The surface's radius is the
// progress bar's radius plus the padding, so the corners are concentric.
Rectangle {
    id: card

    property var job: ({})
    property bool running: false
    property int position: 0
    property real now: Date.now() / 1000
    property string gpuWait: "$HOME/.local/bin/gpu-wait"
    property bool expanded: false  // this card's own toggle
    property bool showAll: false   // widget-wide "All details"
    readonly property bool open: showAll !== expanded
    property bool confirmCancel: false

    readonly property var prog: running && job.progress ? job.progress : null
    readonly property int pad: Kirigami.Units.largeSpacing
    readonly property int barHeight: 6
    readonly property var tok: Tk.pick(Kirigami.Theme.backgroundColor)

    implicitHeight: body.implicitHeight + pad * 2
    radius: Tk.radiusMd
    color: hover.hovered ? tok.surfaceHover : tok.surface
    border.color: running ? tok.borderAccent : tok.border
    border.width: 1
    scale: tap.pressed ? 0.985 : 1

    Behavior on color { ColorAnimation { duration: Kirigami.Units.shortDuration } }
    Behavior on scale { NumberAnimation { duration: 120; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.23, 1, 0.32, 1, 1, 1] } }

    P5Support.DataSource {
        id: exec
        engine: "executable"
        onNewData: function (sourceName, data) { exec.disconnectSource(sourceName) }
    }

    HoverHandler { id: hover; cursorShape: Qt.PointingHandCursor }
    TapHandler { id: tap; onTapped: { card.expanded = !card.expanded; card.confirmCancel = false } }

    ColumnLayout {
        id: body
        anchors.fill: parent
        anchors.margins: card.pad
        spacing: Kirigami.Units.smallSpacing

        RowLayout {
            Layout.fillWidth: true
            spacing: Kirigami.Units.smallSpacing

            // running: a dot in the progress colour; waiting: its queue position
            Item {
                Layout.preferredWidth: Kirigami.Units.gridUnit
                Layout.preferredHeight: titleLabel.implicitHeight
                Rectangle {
                    visible: card.running
                    anchors.centerIn: parent
                    width: 8; height: 8; radius: 4
                    color: card.tok.accent
                    border.width: 3
                    border.color: card.tok.accentGlow
                }
                PlasmaComponents3.Label {
                    visible: !card.running
                    anchors.centerIn: parent
                    text: String(card.position + 1)
                    color: card.tok.text3
                    font.family: Tk.monoFamily
                    font.features: { "tnum": 1 }
                }
            }
            PlasmaComponents3.Label {
                id: titleLabel
                Layout.fillWidth: true
                Layout.preferredWidth: 1  // elide instead of widening the popup
                elide: Text.ElideRight
                maximumLineCount: 1
                text: card.job.title ? card.job.title : "?"
                color: card.tok.text1
                font.bold: card.running
            }
            PlasmaComponents3.Label {
                text: card.running ? Util.formatElapsed(card.job.elapsed_s)
                                   : Util.formatShort(card.now - card.job.submitted_at)
                color: card.tok.text2
                font.family: Tk.monoFamily
                font.features: { "tnum": 1 }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: Kirigami.Units.gridUnit + Kirigami.Units.smallSpacing
            PlasmaComponents3.Label {
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                elide: Text.ElideRight
                maximumLineCount: 1
                font: Kirigami.Theme.smallFont
                color: card.tok.text3
                text: card.job.from ? card.job.from : (card.job.repo ? card.job.repo : "origin not recorded")
            }
            PlasmaComponents3.Label {
                visible: !card.running
                text: "prio " + card.job.effective_priority
                font.family: Tk.monoFamily
                font.pointSize: Kirigami.Theme.smallFont.pointSize
                color: card.tok.text3
                font.features: { "tnum": 1 }
            }
        }

        RowLayout {
            visible: card.prog !== null
            Layout.fillWidth: true
            Layout.leftMargin: Kirigami.Units.gridUnit + Kirigami.Units.smallSpacing
            spacing: Kirigami.Units.largeSpacing

            Rectangle {
                id: track
                Layout.fillWidth: true
                Layout.preferredHeight: card.barHeight
                radius: Tk.radiusSm
                color: card.tok.border
                opacity: card.prog && card.prog.source === "timeout" ? 0.5 : 1.0

                Rectangle {
                    anchors.left: parent.left
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    width: track.width * (card.prog ? Math.max(0, Math.min(1, card.prog.frac)) : 0)
                    radius: Tk.radiusSm
                    color: card.tok.accent
                    Behavior on width { NumberAnimation { duration: Kirigami.Units.longDuration; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.23, 1, 0.32, 1, 1, 1] } }
                }
            }
            PlasmaComponents3.Label {
                text: Util.formatProgress(card.prog)
                font.family: Tk.monoFamily
                font.pointSize: Kirigami.Theme.smallFont.pointSize
                color: card.tok.text2
                font.features: { "tnum": 1 }
            }
        }

        PlasmaComponents3.Label {
            visible: card.running && card.job.room === "cpu" && !!card.job.cpu
            Layout.leftMargin: Kirigami.Units.gridUnit + Kirigami.Units.smallSpacing
            font: Kirigami.Theme.smallFont
            color: card.tok.text2
            text: Util.formatCpuUse(card.job)
        }

        PlasmaComponents3.Label {
            visible: card.running && card.job.idle_flag === true && card.job.room !== "cpu"
            Layout.leftMargin: Kirigami.Units.gridUnit + Kirigami.Units.smallSpacing
            text: "GPU idle " + Util.formatShort(card.job.idle_streak_s)
            color: card.tok.warning
            font.bold: true
        }

        Reveal {
            open: card.open
            Layout.leftMargin: Kirigami.Units.gridUnit + Kirigami.Units.smallSpacing

            PlasmaComponents3.Label {
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                wrapMode: Text.WrapAnywhere
                font.family: Tk.monoFamily
                font.pointSize: Kirigami.Theme.smallFont.pointSize
                color: card.tok.text1
                text: card.job.cmd ? card.job.cmd : ""
            }
            PlasmaComponents3.Label {
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                wrapMode: Text.WrapAnywhere
                font: Kirigami.Theme.smallFont
                color: card.tok.text3
                text: "cwd " + card.job.cwd + "\njob " + card.job.id
                      + (card.job.pane ? " · pane " + card.job.pane : "")
                      + (card.prog && card.prog.note ? "\n" + card.prog.note : "")
            }
            PlasmaComponents3.Button {
                text: card.confirmCancel ? "Really cancel?" : (card.running ? "Cancel (kill)" : "Cancel")
                icon.name: "process-stop"
                onClicked: {
                    if (!card.confirmCancel) {
                        card.confirmCancel = true
                        return
                    }
                    exec.connectSource(card.gpuWait + " cancel " + card.job.id)
                    card.confirmCancel = false
                }
            }
        }
    }
}
