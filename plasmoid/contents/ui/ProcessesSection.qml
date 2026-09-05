import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.plasma.core as PlasmaCore
import org.kde.kirigami as Kirigami
import org.kde.plasma.components 3.0 as PlasmaComponents3
import "util.js" as Util

ColumnLayout {
    id: procSection

    property var processList: []

    // grouped by klass, each group sorted by vram_kib desc; groups themselves
    // ordered alphabetically by klass name for a stable, predictable layout
    readonly property var groupedModel: _buildGroups(processList)

    function _buildGroups(list) {
        var groups = {}
        var order = []
        for (var i = 0; i < list.length; i++) {
            var p = list[i]
            var klass = p.klass ? p.klass : "other"
            if (!groups[klass]) {
                groups[klass] = []
                order.push(klass)
            }
            groups[klass].push(p)
        }
        for (var k in groups) {
            groups[k].sort(function (a, b) {
                return (b.vram_kib ? b.vram_kib : 0) - (a.vram_kib ? a.vram_kib : 0)
            })
        }
        order.sort()
        var result = []
        for (var j = 0; j < order.length; j++)
            result.push({ klass: order[j], items: groups[order[j]] })
        return result
    }

    spacing: Kirigami.Units.smallSpacing

    PlasmaComponents3.Label {
        text: "Processes"
        font.bold: true
    }

    PlasmaComponents3.Label {
        visible: procSection.processList.length === 0
        text: "no GPU processes"
        opacity: 0.7
    }

    Repeater {
        model: procSection.groupedModel
        delegate: ColumnLayout {
            id: groupDelegate
            Layout.fillWidth: true
            required property var modelData

            PlasmaComponents3.Label {
                text: groupDelegate.modelData.klass
                opacity: 0.8
                font.italic: true
            }

            Repeater {
                model: groupDelegate.modelData.items
                delegate: RowLayout {
                    Layout.fillWidth: true
                    required property var modelData

                    PlasmaComponents3.Label {
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        text: modelData.name ? modelData.name : "?"
                    }
                    PlasmaComponents3.Label {
                        text: Util.formatGiB(modelData.vram_kib ? modelData.vram_kib * 1024 : 0) + " GiB"
                              + (modelData.gtt_kib > 0 ? " (+" + Util.formatGiB(modelData.gtt_kib * 1024) + " GTT)" : "")
                    }
                    PlasmaComponents3.Label {
                        visible: modelData.managed === true && modelData.job_id
                        text: "job " + modelData.job_id
                        opacity: 0.7
                    }
                    PlasmaComponents3.Label {
                        visible: modelData.managed === false && modelData.klass !== "desktop"
                        text: "unmanaged"
                        color: Kirigami.Theme.negativeTextColor
                    }
                }
            }
        }
    }
}
