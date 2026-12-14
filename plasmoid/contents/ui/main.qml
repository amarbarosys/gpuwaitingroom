import QtQuick 2.15
import QtQuick.Layouts 1.15
import QtQuick.Controls as QQC2
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util
import "tokens.js" as Tk

PlasmoidItem {
    id: root

    readonly property var tok: Tk.pick(Kirigami.Theme.backgroundColor)
    // degrees C: CPU Tctl and GPU junction (hotspot; edge reads 8-10 C lower), edge if an old daemon sends no junction
    readonly property var cpuTemp: cpuData && cpuData.tctl_c !== null && cpuData.tctl_c !== undefined ? cpuData.tctl_c : null
    readonly property var gpuTemp: !telemetry ? null
        : telemetry.junction_c !== null && telemetry.junction_c !== undefined ? telemetry.junction_c
        : telemetry.temp_c !== null && telemetry.temp_c !== undefined ? telemetry.temp_c : null

    // default is the daemon contract path, /run/user/1000/gpu-waiting-room/state.json (config entry statePath)
    // typed var: qmllint cannot see the kcfg entries on KConfigPropertyMap
    readonly property var cfg: Plasmoid.configuration
    readonly property string statePath: cfg.statePath

    // state.json survives a crashed daemon in /run; older than 15 s means
    // nobody is writing it, so show that instead of frozen numbers
    readonly property bool stale: reader.available && reader.snapshot && (reader.now - reader.snapshot.ts > 15)
    readonly property bool down: stale || (!reader.available && reader.failures > 2)
    readonly property var stateData: reader.available && !stale ? reader.snapshot : null
    readonly property var telemetry: stateData ? stateData.telemetry : null
    // running_jobs arrived with job cards; an older daemon only sends `running`
    readonly property var runningJobs: !stateData ? []
        : stateData.running_jobs ? stateData.running_jobs
        : stateData.running ? [stateData.running] : []
    readonly property var queueList: stateData && stateData.queue ? stateData.queue : []
    readonly property var processList: stateData && stateData.processes ? stateData.processes : []
    readonly property var cpuData: stateData && stateData.cpu ? stateData.cpu : null
    readonly property var cpuRunning: cpuData && cpuData.running_jobs ? cpuData.running_jobs : []
    readonly property var cpuQueue: cpuData && cpuData.queue ? cpuData.queue : []
    readonly property var jobTitles: {
        var m = {}
        var all = runningJobs.concat(queueList, cpuRunning, cpuQueue)
        for (var i = 0; i < all.length; i++)
            if (all[i].id && all[i].title)
                m[all[i].id] = all[i].title
        return m
    }
    readonly property var reclaimInfo: stateData ? stateData.reclaim : null
    readonly property bool thermalHold: stateData ? (stateData.thermal_hold === true) : false
    readonly property int queueDepth: queueList.length
    // running jobs holding the GPU under 5 % busy past --idle-flag-min
    readonly property var idleHolders: stateData && stateData.idle_holders ? stateData.idle_holders : []
    readonly property var memory: stateData && stateData.memory ? stateData.memory : null
    readonly property var alerts: stateData && stateData.alerts ? stateData.alerts : []
    readonly property var allRunning: runningJobs.concat(cpuRunning)
    readonly property real memFraction: memory && memory.mem_total && memory.mem_available !== null
                                        ? Util.frac(memory.mem_total - memory.mem_available, memory.mem_total) : 0

    readonly property real vramUsed: telemetry && telemetry.vram_used !== null && telemetry.vram_used !== undefined ? telemetry.vram_used : 0
    readonly property real vramTotal: telemetry && telemetry.vram_total ? telemetry.vram_total : 0
    readonly property real usedFraction: vramTotal > 0 ? Math.min(vramUsed / vramTotal, 1.0) : 0

    readonly property string tooltipSubText: {
        if (stale)
            return "state.json stale: is gpu-waitd running? (systemctl --user status gpu-waitd)"
        if (!reader.available && reader.failures > 2)
            return "no state.json: is gpu-waitd running? (systemctl --user status gpu-waitd)"
        if (!stateData || !telemetry)
            return "no data yet"
        var temp = telemetry.temp_c !== null && telemetry.temp_c !== undefined ? Util.formatTemp(telemetry.temp_c) : "temp ?"
        var power = telemetry.power_w !== null && telemetry.power_w !== undefined ? Util.formatPower(telemetry.power_w) : "power ?"
        var jobs = ""
        for (var r = 0; r < runningJobs.length; r++)
            jobs += "\n▶ " + runningJobs[r].title
                    + (runningJobs[r].progress ? " " + Util.formatProgress(runningJobs[r].progress) : "")
        for (var c = 0; c < cpuRunning.length; c++)
            jobs += "\n▶ cpu: " + cpuRunning[c].title
                    + (cpuRunning[c].progress ? " " + Util.formatProgress(cpuRunning[c].progress) : "")
        if (cpuData)
            jobs += "\nCPU " + Util.formatPercent(cpuData.busy_percent) + " · " + Util.formatTemp(cpuData.tctl_c)
                    + " · " + Util.formatPower(cpuData.power_w)
        var ram = memory && memory.mem_total
            ? "\nVRAM " + Util.formatGiB(vramUsed) + "/" + Util.formatGiB(vramTotal) + " GiB · RAM "
              + Util.formatGiB(memory.mem_total - memory.mem_available) + "/" + Util.formatGiB(memory.mem_total) + " GiB"
            : ""
        var warn = ""
        for (var i = 0; i < alerts.length; i++)
            warn += "\n⚠ " + alerts[i].title
        return temp + " · " + power + ram + jobs + warn
    }

    Plasmoid.status: (thermalHold || alerts.length > 0 || (reclaimInfo && reclaimInfo.active === true)) ? PlasmaCore.Types.NeedsAttentionStatus : PlasmaCore.Types.PassiveStatus

    StateReader {
        id: reader
        path: root.statePath
        intervalMs: 2000
    }

    AlertLog { id: alertLog }

    compactRepresentation: PlasmaCore.ToolTipArea {
        id: compactRoot
        Layout.minimumWidth: Kirigami.Units.gridUnit * 5
        Layout.preferredWidth: compactRow.implicitWidth + 4  // rings + temps + badges, so the panel gives them room
        Layout.minimumHeight: Kirigami.Units.iconSizes.small
        Layout.fillHeight: true

        mainText: "GPU Waiting Room"
        subText: root.tooltipSubText

        MouseArea {
            anchors.fill: parent
            onClicked: root.expanded = !root.expanded
        }

        TextMetrics {
            id: twoDigits
            text: "00"
            font.family: Tk.monoFamily
            font.bold: true
            font.pixelSize: Math.max(11, (compactRoot.height - 4) * 0.5)
        }

        RowLayout {
            id: compactRow
            anchors.fill: parent
            anchors.margins: 2
            spacing: Kirigami.Units.smallSpacing

            // CPU, GPU busy, VRAM, RAM: one mini ring each, its letter inside
            Repeater {
                model: [
                    { letter: "C", value: root.cpuData && root.cpuData.busy_percent ? root.cpuData.busy_percent / 100 : 0, warn: 0.85, crit: 2 },
                    { letter: "G", value: root.telemetry && root.telemetry.busy_percent ? root.telemetry.busy_percent / 100 : 0, warn: 2, crit: root.thermalHold ? 0 : 2 },
                    { letter: "V", value: root.usedFraction, warn: 0.8, crit: 0.95 },
                    { letter: "R", value: root.memFraction, warn: 0.8, crit: 0.92 }
                ]
                delegate: RowLayout {
                    required property var modelData
                    Layout.fillHeight: true
                    spacing: 2
                    Gauge {
                        Layout.fillHeight: true
                        Layout.preferredWidth: compactRoot.height - 4  // not `height`: implicitWidth would loop on the layout
                        compact: true
                        thickness: Math.max(2, height * 0.14)
                        value: modelData.value
                        warnAt: modelData.warn
                        critAt: modelData.crit
                        centerText: modelData.letter
                    }
                    // the number itself, readable at panel height. No "%": the ring says it is a share,
                    // and a fixed two-digit slot stops the whole panel shifting when 9 becomes 10
                    Text {
                        Layout.alignment: Qt.AlignVCenter
                        Layout.minimumWidth: twoDigits.advanceWidth
                        horizontalAlignment: Text.AlignRight
                        text: Math.round(modelData.value * 100)
                        color: Util.levelColor(modelData.value, modelData.warn, modelData.crit, root.tok)
                        font.family: Tk.monoFamily
                        font.bold: true
                        font.pixelSize: Math.max(11, (compactRoot.height - 4) * 0.5)
                        font.features: { "tnum": 1 }
                    }
                }
            }

            // CPU Tctl over GPU junction, same order as the C and G rings; colour = level
            Column {
                Layout.alignment: Qt.AlignVCenter
                spacing: 0
                Repeater {
                    model: [
                        { tag: "C", temp: root.cpuTemp, warn: 0.85, crit: 0.95 },  // desktop Intel throttles at 100
                        { tag: "G", temp: root.gpuTemp, warn: 0.90, crit: 1.00 }   // junction; red from 85 by scale
                    ]
                    delegate: Text {
                        required property var modelData
                        readonly property color level: modelData.temp === null ? root.tok.text3
                            : Util.levelColor(modelData.temp / 100, modelData.warn, modelData.crit, root.tok)
                        textFormat: Text.StyledText
                        text: "<font color='" + Kirigami.Theme.disabledTextColor + "'>" + modelData.tag + "</font> "
                              + (modelData.temp === null ? "?" : Math.round(modelData.temp) + "°")
                        color: level
                        font.family: Tk.monoFamily
                        font.bold: true
                        font.pixelSize: Math.max(9, (compactRoot.height - 6) / 2.15)
                        font.features: { "tnum": 1 }
                    }
                }
            }

            PlasmaComponents3.Label {
                visible: root.alerts.length > 0
                text: "⚠" + root.alerts.length
                color: Kirigami.Theme.negativeTextColor
                font.bold: true
            }

            PlasmaComponents3.Label {
                visible: root.stale || (!reader.available && reader.failures > 2)
                text: "down"
                color: Kirigami.Theme.negativeTextColor
                font.bold: true
            }

            PlasmaComponents3.Label {
                visible: root.idleHolders.length > 0
                text: "idle"
                color: Kirigami.Theme.neutralTextColor
                font.bold: true
            }

            // jobs running now (both rooms), then jobs waiting: "▶1 +2"
            PlasmaComponents3.Label {
                visible: root.allRunning.length > 0
                text: "▶" + root.allRunning.length
                color: Kirigami.Theme.positiveTextColor
                font.bold: true
            }

            PlasmaComponents3.Label {
                visible: root.queueDepth + root.cpuQueue.length > 0
                text: "+" + (root.queueDepth + root.cpuQueue.length)
                color: Kirigami.Theme.neutralTextColor
                font.bold: true
            }
        }
    }

    fullRepresentation: Item {
        Layout.minimumWidth: Kirigami.Units.gridUnit * 20
        Layout.minimumHeight: Kirigami.Units.gridUnit * 18
        // wide enough for the GPU and CPU queues side by side
        Layout.preferredWidth: Kirigami.Units.gridUnit * 60
        Layout.preferredHeight: Kirigami.Units.gridUnit * 46

        Rectangle {
            anchors.fill: parent
            color: root.tok.bg
        }

        PlasmaComponents3.ScrollView {
            id: scroll
            anchors.fill: parent
            anchors.margins: Kirigami.Units.smallSpacing
            QQC2.ScrollBar.horizontal.policy: QQC2.ScrollBar.AlwaysOff
            contentWidth: availableWidth

            ColumnLayout {
                width: scroll.availableWidth
                spacing: Kirigami.Units.largeSpacing

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.smallSpacing

                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 0
                        PlasmaComponents3.Label {
                            text: "GPU Waiting Room"
                            color: root.tok.text1
                            font.bold: true
                            font.pointSize: Kirigami.Theme.defaultFont.pointSize * 1.25
                        }
                        PlasmaComponents3.Label {
                            text: root.down ? "daemon not responding"
                                : root.allRunning.length + root.queueDepth + root.cpuQueue.length === 0 ? "idle"
                                : root.allRunning.length + " running · " + (root.queueDepth + root.cpuQueue.length) + " waiting"
                            color: root.down ? root.tok.alert : root.tok.text2
                            font.family: Tk.monoFamily
                            font.pointSize: Kirigami.Theme.smallFont.pointSize
                        }
                    }
                    PlasmaComponents3.ToolButton {
                        text: "All details"
                        icon.name: "view-list-details"
                        checkable: true
                        checked: root.cfg.showAllDetails
                        onToggled: root.cfg.showAllDetails = checked
                    }
                }

                AlertStrip {
                    Layout.fillWidth: true
                    recent: alertLog.entries
                    now: reader.now
                    alerts: root.down ? [{ title: "Daemon not responding",
                                           body: "state.json is missing or older than 15 s. Is gpu-waitd running? (systemctl --user status gpu-waitd)",
                                           job_id: null }]
                                      : root.alerts
                }

                // without a live state.json every section would read "?" or "idle", which is a lie: show only the notice
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Kirigami.Units.largeSpacing
                    visible: !root.down

                    // GPU and CPU queues side by side when the popup is wide, stacked when narrow
                    GridLayout {
                        Layout.fillWidth: true
                        columns: scroll.availableWidth >= Kirigami.Units.gridUnit * 34 ? 2 : 1
                        columnSpacing: Kirigami.Units.largeSpacing
                        rowSpacing: Kirigami.Units.largeSpacing

                        QueueSection {
                            Layout.fillWidth: true
                            Layout.preferredWidth: 1
                            Layout.alignment: Qt.AlignTop
                            showAll: root.cfg.showAllDetails
                            title: "GPU queue"
                            runningJobs: root.runningJobs
                            queueList: root.queueList
                            now: reader.now
                        }

                        QueueSection {
                            Layout.fillWidth: true
                            Layout.preferredWidth: 1
                            Layout.alignment: Qt.AlignTop
                            showAll: root.cfg.showAllDetails
                            visible: root.cpuData !== null
                            title: "CPU queue"
                            runningJobs: root.cpuRunning
                            queueList: root.cpuQueue
                            now: reader.now
                        }
                    }

                    MetersSection {
                        Layout.fillWidth: true
                        telemetry: root.telemetry
                        memory: root.memory
                        cpu: root.cpuData
                        jobs: root.allRunning
                        processList: root.processList
                        thermalHold: root.thermalHold
                        reclaimInfo: root.reclaimInfo
                    }

                    ProcessesSection {
                        Layout.fillWidth: true
                        showAll: root.cfg.showAllDetails
                        processList: root.processList
                        jobTitles: root.jobTitles
                    }

                    Kirigami.Separator { Layout.fillWidth: true }

                    CpuSection {
                        Layout.fillWidth: true
                        showAll: root.cfg.showAllDetails
                        cpu: root.cpuData
                        jobTitles: root.jobTitles
                    }

                    Kirigami.Separator { Layout.fillWidth: true }

                    WasteSection {
                        gpuWait: root.cfg.gpuWait
                        Layout.fillWidth: true
                    }
                }

                PlasmaComponents3.Label {
                    Layout.alignment: Qt.AlignHCenter
                    Layout.topMargin: Kirigami.Units.largeSpacing
                    font: Kirigami.Theme.smallFont
                    opacity: 0.7
                    textFormat: Text.StyledText
                    linkColor: Kirigami.Theme.linkColor
                    text: 'Built with ❤️ in <a href="https://amarbaro.org">amarbaro.org</a> labs'
                    onLinkActivated: link => Qt.openUrlExternally(link)
                }
            }
        }
    }
}
