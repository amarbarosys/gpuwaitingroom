import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.kirigami as Kirigami

// Content that folds open and shut: height and opacity ease out in one short
// move, so a click that changes its mind mid-way retargets instead of
// restarting. Hidden (and out of the parent layout's spacing) once closed.
Item {
    id: reveal

    property bool open: false
    default property alias content: column.data
    property alias spacing: column.spacing

    Layout.fillWidth: true
    clip: true
    visible: implicitHeight > 0.5
    implicitHeight: open ? column.implicitHeight : 0
    opacity: open ? 1 : 0

    Behavior on implicitHeight { NumberAnimation { duration: Kirigami.Units.shortDuration; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.23, 1, 0.32, 1, 1, 1] } }
    Behavior on opacity { NumberAnimation { duration: Kirigami.Units.shortDuration; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.23, 1, 0.32, 1, 1, 1] } }

    ColumnLayout {
        id: column
        width: reveal.width
        spacing: Kirigami.Units.smallSpacing
    }
}
