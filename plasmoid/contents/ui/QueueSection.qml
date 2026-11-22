import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3

// Running jobs first, then the waiting ones in admission order.
ColumnLayout {
    id: queueSection

    property var runningJobs: []
    property var queueList: []
    property real now: Date.now() / 1000
    property string title: "GPU queue"
    property bool showAll: false

    spacing: Kirigami.Units.smallSpacing

    SectionTitle {
        text: queueSection.title
        count: queueSection.runningJobs.length + queueSection.queueList.length === 0 ? ""
               : queueSection.runningJobs.length + " running · " + queueSection.queueList.length + " waiting"
    }

    PlasmaComponents3.Label {
        visible: queueSection.runningJobs.length === 0 && queueSection.queueList.length === 0
        text: "Nothing running or waiting"
        opacity: 0.7
    }

    Repeater {
        model: queueSection.runningJobs
        delegate: JobCard {
            required property var modelData
            Layout.fillWidth: true
            job: modelData
            running: true
            now: queueSection.now
            showAll: queueSection.showAll
        }
    }

    Repeater {
        model: queueSection.queueList
        delegate: JobCard {
            required property var modelData
            required property int index
            Layout.fillWidth: true
            job: modelData
            position: index
            now: queueSection.now
            showAll: queueSection.showAll
        }
    }
}
