import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "tokens.js" as Tk

// Section heading in the amarbaro label style: a brand-olive tick, mono
// uppercase title, optional count on the right.
RowLayout {
    id: head
    readonly property var tok: Tk.pick(Kirigami.Theme.backgroundColor)
    property alias text: title.text
    property string count: ""

    Layout.fillWidth: true
    spacing: Kirigami.Units.smallSpacing

    Rectangle {
        Layout.preferredWidth: 3
        Layout.preferredHeight: title.implicitHeight * 0.8
        radius: Tk.radiusSm
        color: head.tok.accent
    }
    PlasmaComponents3.Label {
        id: title
        Layout.fillWidth: true
        color: head.tok.text2
        font.family: Tk.monoFamily
        font.bold: true
        font.pointSize: Kirigami.Theme.smallFont.pointSize
        font.capitalization: Font.AllUppercase
        font.letterSpacing: 1
    }
    PlasmaComponents3.Label {
        visible: head.count !== ""
        text: head.count
        color: head.tok.text3
        font.family: Tk.monoFamily
        font.pointSize: Kirigami.Theme.smallFont.pointSize
    }
}
