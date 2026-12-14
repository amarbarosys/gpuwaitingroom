import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util
import "tokens.js" as Tk

// Active alerts as amarbaro callouts (soft tinted surface, 3 px stripe):
// urgent (whole box) ones alert-red, per-job ones warning-amber. Below them the
// last few fired alerts from alerts.log, quieter, so a toast you missed is
// still readable. Entries repeating an active alert are not shown twice.
ColumnLayout {
    id: strip

    readonly property var tok: Tk.pick(Kirigami.Theme.backgroundColor)
    property var alerts: []
    property var recent: []     // alerts.log entries, newest first
    property real now: Date.now() / 1000
    property int recentMax: 3
    property int recentMaxAgeS: 3600

    readonly property var recentShown: {
        var active = {}
        for (var i = 0; i < alerts.length; i++)
            active[alerts[i].title] = true
        // one row per title (newest time, repeat count), nothing older than recentMaxAgeS:
        // three "RAM pressure" lines from an hour ago said nothing about the box now
        var out = [], seen = {}
        for (var j = 0; j < recent.length; j++) {
            var e = recent[j]
            if (active[e.title] || now - e.t > recentMaxAgeS)
                continue
            if (seen[e.title]) {
                seen[e.title].count += 1
                continue
            }
            if (out.length >= recentMax)
                continue
            seen[e.title] = { t: e.t, title: e.title, urgent: e.urgent, count: 1 }
            out.push(seen[e.title])
        }
        return out
    }

    spacing: Kirigami.Units.smallSpacing

    Repeater {
        model: strip.alerts
        delegate: Rectangle {
            id: box
            required property var modelData
            readonly property color tone: modelData.job_id ? strip.tok.warning : strip.tok.alert
            Layout.fillWidth: true
            implicitHeight: alertRow.implicitHeight + Kirigami.Units.largeSpacing * 2
            radius: Tk.radiusMd
            color: modelData.job_id ? strip.tok.warningSoft : strip.tok.alertSoft
            border.color: Qt.rgba(tone.r, tone.g, tone.b, 0.45)
            border.width: 1

            Rectangle {  // left stripe
                anchors { left: parent.left; top: parent.top; bottom: parent.bottom; margins: 1 }
                width: 3
                radius: Tk.radiusSm
                color: box.tone
            }
            RowLayout {
                id: alertRow
                anchors.fill: parent
                anchors.margins: Kirigami.Units.largeSpacing
                anchors.leftMargin: Kirigami.Units.largeSpacing + 4
                spacing: Kirigami.Units.largeSpacing
                Kirigami.Icon {
                    source: "dialog-warning"
                    color: box.tone
                    Layout.preferredWidth: Kirigami.Units.iconSizes.smallMedium
                    Layout.preferredHeight: Kirigami.Units.iconSizes.smallMedium
                    Layout.alignment: Qt.AlignTop
                }
                PlasmaComponents3.Label {
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1
                    wrapMode: Text.WordWrap
                    textFormat: Text.StyledText
                    color: strip.tok.text1
                    text: "<b>" + modelData.title + "</b><br>" + modelData.body
                }
            }
        }
    }

    Repeater {
        model: strip.recentShown
        delegate: RowLayout {
            id: row
            required property var modelData
            readonly property color tone: modelData.urgent ? strip.tok.alert : strip.tok.warning
            Layout.fillWidth: true
            Layout.leftMargin: Kirigami.Units.smallSpacing
            spacing: Kirigami.Units.smallSpacing

            Rectangle { width: 6; height: 6; radius: 3; color: row.tone; Layout.alignment: Qt.AlignVCenter }
            PlasmaComponents3.Label {
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                elide: Text.ElideRight
                maximumLineCount: 1
                font: Kirigami.Theme.smallFont
                color: strip.tok.text2
                text: row.modelData.title + (row.modelData.count > 1 ? " ×" + row.modelData.count : "")
            }
            PlasmaComponents3.Label {
                text: Util.formatShort(strip.now - row.modelData.t) + " ago"
                font.family: Tk.monoFamily
                font.pointSize: Kirigami.Theme.smallFont.pointSize
                color: strip.tok.text3
                font.features: { "tnum": 1 }
            }
        }
    }
}
