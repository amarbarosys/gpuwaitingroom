import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.plasma.core as PlasmaCore
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util

ColumnLayout {
    id: queueSection

    property var runningJob: null
    property var queueList: []

    spacing: Kirigami.Units.smallSpacing

    PlasmaComponents3.Label {
        text: "Queue"
        font.bold: true
    }

    PlasmaComponents3.Label {
        visible: !queueSection.runningJob && queueSection.queueList.length === 0
        text: "queue idle"
        opacity: 0.7
    }

    RowLayout {
        visible: queueSection.runningJob !== null
        Layout.fillWidth: true

        PlasmaComponents3.Label {
            Layout.fillWidth: true
            elide: Text.ElideRight
            text: queueSection.runningJob ? ("▶ " + (queueSection.runningJob.cmd ? queueSection.runningJob.cmd : "?")) : ""
        }
        PlasmaComponents3.Label {
            text: queueSection.runningJob ? Util.formatElapsed(queueSection.runningJob.elapsed_s) : ""
            opacity: 0.7
        }
        PlasmaComponents3.Label {
            visible: queueSection.runningJob && queueSection.runningJob.predicted_remaining_s !== null && queueSection.runningJob.predicted_remaining_s !== undefined
            text: queueSection.runningJob ? Util.formatEta(queueSection.runningJob.predicted_remaining_s) : ""
            opacity: 0.7
        }
    }

    // waiting jobs always show effective priority; predicted_wall_s is only
    // meaningful (and only sent by the daemon) once the running job carries
    // predicted_remaining_s, so its presence alone gates the extra text
    Repeater {
        model: queueSection.queueList
        delegate: RowLayout {
            Layout.fillWidth: true
            required property var modelData

            PlasmaComponents3.Label {
                Layout.fillWidth: true
                elide: Text.ElideRight
                text: modelData.cmd ? modelData.cmd : "?"
            }
            PlasmaComponents3.Label {
                text: "priority " + (modelData.effective_priority !== null && modelData.effective_priority !== undefined ? modelData.effective_priority : "?")
                opacity: 0.7
            }
            PlasmaComponents3.Label {
                visible: modelData.predicted_wall_s !== null && modelData.predicted_wall_s !== undefined
                text: Util.formatEta(modelData.predicted_wall_s)
                opacity: 0.7
            }
        }
    }
}
