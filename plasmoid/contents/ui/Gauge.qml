import QtQuick 2.15
import QtQuick.Shapes
import org.kde.kirigami as Kirigami
import "util.js" as Util
import "tokens.js" as Tk

// A 270° ring gauge, open at the bottom where the label sits. `value` (0..1)
// is the whole reading; `segments` [{frac, color}] colour the part of it each
// job owns, stacked from the start of the arc; the rest of `value` is drawn in
// the level colour (positive, neutral at `warnAt`, negative at `critAt`).
Item {
    id: gauge

    property real value: 0
    property var segments: []
    property string centerText: ""
    property string unitText: ""
    property string label: ""
    property real warnAt: 2   // > 1: never
    property real critAt: 2
    property real thickness: Math.max(3, width * 0.09)
    property bool compact: false

    readonly property real clamped: Math.max(0, Math.min(1, value))
    readonly property var tok: Tk.pick(Kirigami.Theme.backgroundColor)
    readonly property color levelColor: Util.levelColor(clamped, warnAt, critAt, tok)
    // panel (compact): the track borrows the panel text colour; popup: the amarbaro border token
    readonly property color trackColor: compact ? Qt.rgba(Kirigami.Theme.textColor.r, Kirigami.Theme.textColor.g,
                                                          Kirigami.Theme.textColor.b, 0.18) : tok.border
    readonly property color inkColor: compact ? Kirigami.Theme.textColor : tok.text1
    readonly property var stacked: {
        var out = [], at = 0
        for (var i = 0; i < segments.length; i++) {
            var f = Math.max(0, Math.min(segments[i].frac, clamped - at))
            if (f > 0.002)
                out.push({ start: at, frac: f, color: segments[i].color })
            at += f
        }
        if (clamped - at > 0.002)
            out.push({ start: at, frac: clamped - at, color: levelColor })
        return out
    }
    readonly property real r: Math.min(width, height) / 2 - thickness / 2

    implicitWidth: Kirigami.Units.gridUnit * 5
    implicitHeight: implicitWidth

    component Arc: Shape {
        property real start: 0
        property real frac: 1
        property color stroke: Kirigami.Theme.textColor
        anchors.fill: parent
        preferredRendererType: Shape.CurveRenderer
        ShapePath {
            strokeColor: stroke
            strokeWidth: gauge.thickness
            fillColor: "transparent"
            capStyle: ShapePath.FlatCap
            PathAngleArc {
                centerX: gauge.width / 2
                centerY: gauge.height / 2
                radiusX: gauge.r
                radiusY: gauge.r
                startAngle: 135 + 270 * start
                sweepAngle: 270 * frac
            }
        }
    }

    Arc {  // track
        stroke: gauge.trackColor
    }
    Repeater {
        model: gauge.stacked
        delegate: Arc {
            required property var modelData
            start: modelData.start
            frac: modelData.frac
            stroke: modelData.color
        }
    }

    Column {
        anchors.centerIn: parent
        anchors.verticalCenterOffset: gauge.compact ? 0 : -gauge.height * 0.03
        spacing: 0
        Text {
            anchors.horizontalCenter: parent.horizontalCenter
            text: gauge.centerText
            color: gauge.inkColor
            font.family: Tk.monoFamily
            font.pixelSize: gauge.compact ? Math.max(8, gauge.height * 0.42) : gauge.height * 0.24
            font.bold: true
            font.features: { "tnum": 1 }
        }
        Text {
            visible: !gauge.compact && gauge.unitText !== ""
            anchors.horizontalCenter: parent.horizontalCenter
            text: gauge.unitText
            color: gauge.tok.text3
            font.family: Tk.monoFamily
            font.pixelSize: gauge.height * 0.11
        }
    }
    Text {
        visible: !gauge.compact
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        text: gauge.label
        color: gauge.tok.text2
        font.family: Tk.monoFamily
        font.pixelSize: gauge.height * 0.12
        font.bold: true
        font.letterSpacing: 1
    }
}
