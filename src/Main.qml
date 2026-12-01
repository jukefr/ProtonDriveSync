import QtQuick
import QtQuick.Controls.Basic as Basic
import QtQuick.Layouts

Basic.ApplicationWindow {
    id: window
    visible: false
    width: 400
    height: 580
    minimumWidth: 400
    maximumWidth: 400
    minimumHeight: 580
    maximumHeight: 580
    title: qsTr("ProtonDriveSync")
    color: base
    font.family: "Adwaita Sans"
    palette.window: base
    palette.windowText: ink
    palette.text: ink
    palette.buttonText: ink
    palette.highlight: accent
    palette.highlightedText: theme.accentForeground
    palette.base: panel

    readonly property color base: "#1c1c1e"
    readonly property color surface: "#242426"
    readonly property color panel: "#2c2c2e"
    readonly property color line: "#3a3a3c"
    readonly property color ink: "#f5f5f7"
    readonly property color secondary: "#a1a1a6"
    readonly property color accent: theme.accent
    readonly property color okColor: "#34d399"
    readonly property color warnColor: "#f59e0b"
    readonly property color errColor: "#f87171"
    readonly property bool canConfigure: !backend.busy && !backend.active
    readonly property bool hasPaths: backend.folder.length > 0 && backend.remote.trim().length > 0
    property bool activity: false
    Component.onCompleted: activity = hasPaths

    onClosing: function(close) {
        if (tray.available) {
            close.accepted = false
            window.hide()
        }
    }

    function stateColor(state) {
        if (state === "current") return okColor
        if (state === "checking" || state === "syncing") return accent
        if (state === "held") return warnColor
        if (state === "retrying" || state === "error") return errColor
        return secondary
    }

    function stateGlyph(state) {
        if (state === "current") return "✓"
        if (state === "checking" || state === "syncing") return "↻"
        if (state === "held") return "!"
        if (state === "retrying" || state === "error") return "×"
        return "‖"
    }

    function stateTitle(state) {
        if (state === "current") return qsTr("Your files are up to date")
        if (state === "syncing") return backend.status
        if (state === "checking") return qsTr("Checking for changes…")
        if (state === "held") return qsTr("Some changes need attention")
        if (state === "retrying") return qsTr("Sync interrupted — retrying")
        if (state === "error") return qsTr("Sync service stopped with an error")
        return backend.approved ? qsTr("Ready to start syncing") : qsTr("Sync is paused")
    }

    function actionColor(action) {
        if (action === "uploaded" || action === "downloaded" || action === "created"
            || action === "created-local" || action === "moved-drive" || action === "moved-local") return okColor
        if (action === "conflict" || action === "conflict-copy" || action === "delete-conflict" || action === "held-deletion") return warnColor
        if (action === "error") return errColor
        if (action.startsWith("will-")) return accent
        return secondary
    }

    function fileNameOf(path) {
        var idx = path.lastIndexOf("/")
        return idx >= 0 ? path.slice(idx + 1) : path
    }

    function parentPathOf(path) {
        var idx = path.lastIndexOf("/")
        return idx >= 0 ? path.slice(0, idx) : ""
    }

    component Copy: Basic.Label {
        color: window.ink
        font.pixelSize: 13
        textFormat: Text.PlainText
    }

    component Caption: Copy {
        color: window.secondary
        font.pixelSize: 12
        wrapMode: Text.Wrap
    }

    component Action: Basic.Button {
        id: button
        property bool suggested: false
        property bool quiet: false
        flat: quiet
        hoverEnabled: true
        horizontalPadding: 12
        verticalPadding: 7
        implicitHeight: Math.max(32, implicitContentHeight + topPadding + bottomPadding)
        font.pixelSize: 13
        font.weight: Font.DemiBold
        opacity: enabled ? 1 : 0.45
        contentItem: Copy {
            text: button.text
            font: button.font
            color: button.suggested ? theme.accentForeground : window.ink
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
        background: Rectangle {
            radius: 8
            color: button.suggested ? (button.down ? Qt.darker(window.accent, 1.15) : window.accent)
                                   : button.down ? "#48484a" : button.hovered ? "#3a3a3c"
                                   : button.quiet ? "transparent" : "#343436"
            border.width: button.visualFocus ? 2 : (button.quiet || button.suggested ? 0 : 1)
            border.color: button.visualFocus ? (button.suggested ? theme.accentForeground : window.accent) : window.line
        }
    }

    component Group: Rectangle {
        Layout.fillWidth: true
        color: window.surface
        radius: 10
        border.color: window.line
        implicitHeight: contents.implicitHeight + 24
        default property alias entries: contents.data
        ColumnLayout {
            id: contents
            anchors.fill: parent
            anchors.margins: 12
            spacing: 10
        }
    }

    component Divider: Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 1
        color: window.line
    }

    Shortcut { sequence: "Ctrl+Q"; onActivated: Qt.quit() }
    Shortcut { sequence: "Escape"; enabled: tray.available && !help.opened && !details.opened && !remoteField.activeFocus && !patternsField.activeFocus; onActivated: window.hide() }
    Shortcut { sequence: "Q"; enabled: !help.opened && !details.opened && !remoteField.activeFocus && !patternsField.activeFocus; onActivated: window.close() }
    Shortcut { sequence: "?"; enabled: !details.opened && !remoteField.activeFocus && !patternsField.activeFocus; onActivated: help.opened ? help.close() : help.open() }

    header: Rectangle {
        implicitHeight: 54
        color: window.surface
        Rectangle { anchors.bottom: parent.bottom; width: parent.width; height: 1; color: window.line }
        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 16
            anchors.rightMargin: 12
            spacing: 8

            Rectangle {
                Layout.preferredWidth: 10
                Layout.preferredHeight: 10
                radius: 5
                color: window.stateColor(backend.syncState)
            }
            Copy {
                text: qsTr("ProtonDriveSync")
                font.pixelSize: 14
                font.weight: Font.Bold
                Layout.fillWidth: true
            }

            Rectangle {
                color: window.base
                radius: 8
                border.color: window.line
                implicitHeight: 32
                implicitWidth: tabRow.implicitWidth + 4
                RowLayout {
                    id: tabRow
                    anchors.centerIn: parent
                    spacing: 2
                    Action {
                        text: qsTr("Activity")
                        implicitHeight: 28
                        horizontalPadding: 10
                        verticalPadding: 4
                        quiet: !window.activity
                        Accessible.selected: window.activity
                        onClicked: window.activity = true
                    }
                    Action {
                        text: qsTr("Config")
                        implicitHeight: 28
                        horizontalPadding: 10
                        verticalPadding: 4
                        quiet: window.activity
                        Accessible.name: qsTr("Config")
                        Accessible.selected: !window.activity
                        onClicked: window.activity = false
                    }
                }
            }

            Action { text: "?"; quiet: true; horizontalPadding: 8; Accessible.name: qsTr("Help"); onClicked: help.open() }
        }
    }

    // Config view
    Basic.ScrollView {
        anchors.fill: parent
        visible: !window.activity
        clip: true
        contentWidth: availableWidth
        contentHeight: setup.implicitHeight + setup.y + 12
        ColumnLayout {
            id: setup
            x: 12
            y: 12
            width: Math.max(200, widthAvailable - 24)
            readonly property real widthAvailable: window.width
            spacing: 10

            Group {
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 10
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 2
                        Copy { text: qsTr("Proton Drive account"); font.weight: Font.DemiBold }
                        Caption {
                            Layout.fillWidth: true
                            text: backend.connectionStatus
                            color: backend.connected ? window.okColor : window.secondary
                        }
                    }
                    Action {
                        text: backend.signingIn ? qsTr("Cancel")
                            : (backend.connected ? qsTr("Check again") : qsTr("Sign in…"))
                        quiet: backend.connected && !backend.signingIn
                        enabled: backend.signingIn
                            || (!backend.busy && !backend.checkingConnection && (backend.connected || window.canConfigure))
                        onClicked: backend.signingIn ? backend.cancelLogin()
                            : (backend.connected ? backend.checkConnection() : backend.login())
                    }
                    Action {
                        text: qsTr("Check")
                        quiet: true
                        visible: !backend.connected && !backend.signingIn
                        enabled: !backend.busy && !backend.checkingConnection
                        Accessible.name: qsTr("Check sign-in")
                        onClicked: backend.checkConnection()
                    }
                }
            }

            Group {
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 10
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 2
                        Copy { text: qsTr("Local folder"); font.weight: Font.DemiBold }
                        Caption {
                            Layout.fillWidth: true
                            text: backend.folder || qsTr("No folder selected")
                            wrapMode: Text.NoWrap
                            elide: Text.ElideMiddle
                            HoverHandler { id: folderHover }
                            Basic.ToolTip.visible: folderHover.hovered && truncated
                            Basic.ToolTip.text: text
                        }
                    }
                    Action { text: qsTr("Choose…"); enabled: window.canConfigure; onClicked: backend.chooseFolder() }
                }
                Divider {}
                Copy { text: qsTr("Proton Drive folder (under My files)"); font.weight: Font.DemiBold }
                Basic.TextField {
                    id: remoteField
                    Layout.fillWidth: true
                    implicitHeight: 36
                    font.pixelSize: 13
                    color: window.ink
                    placeholderTextColor: window.secondary
                    leftPadding: 10
                    rightPadding: 10
                    placeholderText: qsTr("e.g. Projects or Work/Projects")
                    Accessible.name: qsTr("Folder in Proton Drive’s My files")
                    readOnly: !window.canConfigure
                    text: backend.remote
                    onTextEdited: backend.remote = text
                    background: Rectangle {
                        radius: 7
                        color: window.base
                        border.width: remoteField.activeFocus ? 2 : 1
                        border.color: remoteField.activeFocus ? window.accent : window.line
                    }
                }
            }

            Group {
                RowLayout {
                    Layout.fillWidth: true
                    Copy { text: qsTr("Ignore patterns"); font.weight: Font.DemiBold; Layout.fillWidth: true }
                    Action {
                        text: qsTr("Reset defaults")
                        quiet: true
                        enabled: window.canConfigure
                        onClicked: backend.resetIgnorePatterns()
                    }
                }
                Caption {
                    Layout.fillWidth: true
                    text: qsTr("Shell-style basename patterns, one per line. Default exclusions are pre-filled; edit or remove them as needed.")
                }
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 150
                    radius: 7
                    color: window.base
                    border.width: patternsField.activeFocus ? 2 : 1
                    border.color: patternsField.activeFocus ? window.accent : window.line
                    Basic.ScrollView {
                        anchors.fill: parent
                        anchors.margins: 2
                        clip: true
                        contentWidth: availableWidth
                        Basic.TextArea {
                            id: patternsField
                            width: parent.width
                            font.pixelSize: 13
                            color: window.ink
                            placeholderTextColor: window.secondary
                            placeholderText: qsTr("For example: *.tmp")
                            Accessible.name: qsTr("Ignore patterns")
                            readOnly: !window.canConfigure
                            text: backend.ignorePatterns
                            onTextChanged: if (text !== backend.ignorePatterns) backend.ignorePatterns = text
                            background: null
                        }
                    }
                }
                Caption {
                    Layout.fillWidth: true
                    text: qsTr("Applies to matching file and folder names on both sides. Existing copies are not deleted.")
                }
            }

            Group {
                Basic.CheckBox {
                    text: qsTr("Sync file deletions both ways")
                    checked: backend.propagateDeletions
                    enabled: window.canConfigure
                    onToggled: backend.propagateDeletions = checked
                    palette.windowText: window.ink
                    palette.highlight: window.accent
                }
                Caption {
                    Layout.fillWidth: true
                    text: (backend.active
                        ? (backend.propagateDeletions ? qsTr("On · Pause sync to change this setting.")
                                                     : qsTr("Off · Pause sync to enable file deletions."))
                        : qsTr("On by default. Deleted files go to Drive Trash or local recovery, with a 25-file safety limit."))
                }
                Action {
                    visible: backend.active
                    text: qsTr("Pause sync to edit settings")
                    enabled: !backend.busy
                    onClicked: backend.stop()
                }
            }

            Group {
                RowLayout {
                    Layout.fillWidth: true
                    spacing: 10
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 2
                        Copy { text: qsTr("Support development"); font.weight: Font.DemiBold }
                        Caption {
                            Layout.fillWidth: true
                            text: qsTr("ProtonDriveSync is free and open-source.")
                        }
                    }
                    Action {
                        text: qsTr("Ko-fi ↗")
                        quiet: true
                        onClicked: backend.openSupport()
                    }
                }
            }
            Item { Layout.preferredHeight: 8 }
        }
    }

    // Dropbox-style Activity view
    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 12
        visible: window.activity
        spacing: 10

        // Status summary card
        Rectangle {
            Layout.fillWidth: true
            color: window.surface
            radius: 10
            border.color: window.line
            implicitHeight: summaryCol.implicitHeight + 20

            ColumnLayout {
                id: summaryCol
                anchors.fill: parent
                anchors.margins: 10
                spacing: 8

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 10

                    Rectangle {
                        Layout.preferredWidth: 34
                        Layout.preferredHeight: 34
                        radius: 17
                        color: Qt.rgba(window.stateColor(backend.syncState).r,
                                       window.stateColor(backend.syncState).g,
                                       window.stateColor(backend.syncState).b, 0.18)
                        border.width: 1
                        border.color: Qt.rgba(window.stateColor(backend.syncState).r,
                                              window.stateColor(backend.syncState).g,
                                              window.stateColor(backend.syncState).b, 0.45)
                        Copy {
                            anchors.centerIn: parent
                            text: window.stateGlyph(backend.syncState)
                            font.pixelSize: 15
                            font.weight: Font.Bold
                            color: window.stateColor(backend.syncState)
                        }
                    }

                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 2
                        Copy {
                            Layout.fillWidth: true
                            text: window.stateTitle(backend.syncState)
                            font.pixelSize: 13
                            font.weight: Font.Bold
                            elide: Text.ElideRight
                        }
                        Caption {
                            Layout.fillWidth: true
                            text: window.hasPaths
                                  ? qsTr("%1  ⇄  My files/%2").arg(backend.folderName).arg(backend.remote)
                                  : qsTr("Choose a folder in Config to get started.")
                            wrapMode: Text.NoWrap
                            elide: Text.ElideMiddle
                        }
                    }
                }

                // Live progress bar during active sync transfers
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 5
                    radius: 3
                    color: window.base
                    visible: backend.active && backend.progressTotal > 0
                    Rectangle {
                        height: parent.height
                        radius: 3
                        color: window.accent
                        width: backend.progressTotal > 0
                               ? Math.max(8, parent.width * Math.min(1, backend.progressDone / backend.progressTotal))
                               : 0
                        Behavior on width { NumberAnimation { duration: 250; easing.type: Easing.OutCubic } }
                    }
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 6
                    Action {
                        Layout.fillWidth: true
                        text: qsTr("Open folder")
                        implicitHeight: 28
                        verticalPadding: 4
                        enabled: backend.folder.length > 0
                        onClicked: backend.openLocalFolder()
                    }
                    Action {
                        Layout.fillWidth: true
                        text: qsTr("Proton Drive ↗")
                        implicitHeight: 28
                        verticalPadding: 4
                        onClicked: backend.openDriveWeb()
                    }
                }
            }
        }

        // Sign-in prompt when disconnected
        Rectangle {
            Layout.fillWidth: true
            visible: !backend.connected && !backend.checkingConnection && !backend.active
            color: Qt.rgba(window.warnColor.r, window.warnColor.g, window.warnColor.b, 0.12)
            border.color: Qt.rgba(window.warnColor.r, window.warnColor.g, window.warnColor.b, 0.35)
            radius: 8
            implicitHeight: authBanner.implicitHeight + 16
            RowLayout {
                id: authBanner
                anchors.fill: parent
                anchors.margins: 8
                anchors.leftMargin: 12
                Caption {
                    Layout.fillWidth: true
                    color: window.ink
                    text: qsTr("Sign in to Proton Drive to start syncing.")
                }
                Action { text: qsTr("Open Config"); onClicked: window.activity = false }
            }
        }

        // Feed header
        RowLayout {
            Layout.fillWidth: true
            spacing: 6
            Copy {
                text: qsTr("Recent activity")
                font.weight: Font.DemiBold
                color: window.secondary
                Layout.fillWidth: true
            }
            Caption {
                text: rows.count > 0 ? qsTr("%1 items").arg(rows.count) : ""
            }
            Action {
                text: qsTr("Details")
                quiet: true
                enabled: backend.log.length > 0
                onClicked: details.open()
            }
            Action {
                text: qsTr("Refresh")
                quiet: true
                enabled: !backend.busy
                onClicked: backend.refresh()
            }
        }

        // Dropbox-style activity list
        Rectangle {
            id: table
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: 10
            color: window.surface
            border.color: window.line

            ListView {
                id: rows
                objectName: "activityRows"
                anchors.fill: parent
                anchors.margins: 1
                clip: true
                model: backend.activityModel
                property real savedContentY: 0
                property bool wasAtBeginning: true
                Connections {
                    target: backend.activityModel
                    function onRowsAboutToBeInserted() {
                        rows.wasAtBeginning = rows.atYBeginning
                    }
                    function onRowsInserted() {
                        if (rows.wasAtBeginning)
                            rows.positionViewAtBeginning()
                    }
                    function onModelAboutToBeReset() {
                        rows.savedContentY = rows.contentY
                    }
                    function onModelReset() {
                        if (rows.savedContentY > 0 && rows.count > 0) {
                            var maxY = Math.max(0, rows.contentHeight - rows.height)
                            rows.contentY = Math.min(rows.savedContentY, maxY)
                        }
                    }
                }
                activeFocusOnTab: count > 0
                keyNavigationEnabled: true
                Accessible.name: qsTr("Sync activity")
                Keys.onReturnPressed: openCurrent()
                Keys.onEnterPressed: openCurrent()
                Keys.onSpacePressed: openCurrent()
                function openCurrent() {
                    if (currentItem && currentItem.itemUid.length)
                        backend.openDrive(currentItem.itemUid)
                }
                Basic.ScrollBar.vertical: Basic.ScrollBar {}
                delegate: Basic.ItemDelegate {
                    id: entry
                    required property string itemPath
                    required property string itemAction
                    required property string itemLabel
                    required property string itemTime
                    required property string itemUid
                    required property bool itemFolder
                    required property int index
                    readonly property bool linked: itemUid.length > 0
                    readonly property string destination: itemFolder ? qsTr("Open folder in Proton Drive") : qsTr("Open file in Proton Drive")
                    readonly property string parentPath: window.parentPathOf(itemPath)
                    readonly property color badgeColor: window.actionColor(itemAction)
                    width: rows.width
                    height: parentPath.length > 0 ? 54 : 46
                    leftPadding: 12
                    rightPadding: 12
                    hoverEnabled: true
                    focusPolicy: Qt.NoFocus
                    Accessible.name: itemPath + ", " + itemLabel + ", " + itemTime
                    Accessible.description: linked ? destination : ""
                    onClicked: {
                        rows.currentIndex = index
                        rows.forceActiveFocus()
                        if (linked)
                            backend.openDrive(itemUid)
                    }
                    HoverHandler { cursorShape: entry.linked ? Qt.PointingHandCursor : Qt.ArrowCursor }
                    Basic.ToolTip.visible: hovered
                    Basic.ToolTip.delay: 650
                    Basic.ToolTip.text: itemPath + (linked ? " — " + destination : "")
                    background: Rectangle {
                        color: entry.down || (rows.activeFocus && rows.currentIndex === entry.index) ? "#3a3a3c"
                               : entry.hovered && entry.linked ? "#2f2f32" : "transparent"
                        Rectangle { anchors.bottom: parent.bottom; x: 12; width: parent.width - 24; height: 1; color: window.line; opacity: 0.6 }
                    }
                    contentItem: RowLayout {
                        spacing: 10
                        Rectangle {
                            Layout.preferredWidth: 8
                            Layout.preferredHeight: 8
                            radius: 4
                            color: entry.badgeColor
                        }
                        ColumnLayout {
                            Layout.fillWidth: true
                            spacing: 1
                            Copy {
                                text: window.fileNameOf(entry.itemPath)
                                Layout.fillWidth: true
                                elide: Text.ElideMiddle
                                font.weight: Font.Medium
                            }
                            Caption {
                                visible: entry.parentPath.length > 0
                                text: entry.parentPath
                                Layout.fillWidth: true
                                wrapMode: Text.NoWrap
                                elide: Text.ElideMiddle
                                font.pixelSize: 11
                            }
                        }
                        ColumnLayout {
                            spacing: 1
                            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
                            Copy {
                                Layout.alignment: Qt.AlignRight
                                text: entry.itemLabel
                                font.pixelSize: 12
                                font.weight: Font.DemiBold
                                color: entry.badgeColor
                            }
                            Caption {
                                Layout.alignment: Qt.AlignRight
                                visible: entry.itemTime.length > 0
                                text: entry.itemTime
                                wrapMode: Text.NoWrap
                                font.pixelSize: 11
                            }
                        }
                        Copy {
                            text: entry.linked ? "↗" : ""
                            color: entry.hovered ? window.accent : window.secondary
                            horizontalAlignment: Text.AlignHCenter
                            Layout.preferredWidth: 16
                        }
                    }
                }
                Caption {
                    anchors.centerIn: parent
                    width: parent.width - 36
                    horizontalAlignment: Text.AlignHCenter
                    visible: rows.count === 0
                    text: backend.busy ? qsTr("Checking for activity…") :
                        backend.active ? qsTr("No recent file activity yet.\nChanges will appear here as files sync.") :
                        backend.canStart ? qsTr("No recent file activity yet.\nClick Resume sync or Preview below.") :
                        qsTr("No recent file activity yet.\nClick Preview to inspect your folder pair.")
                }
            }
        }
    }

    Basic.Dialog {
        id: details
        anchors.centerIn: parent
        width: Math.min(window.width - 36, 620)
        height: Math.min(window.height - 42, 460)
        modal: true
        title: qsTr("Sync details")
        standardButtons: Basic.Dialog.Close
        background: Rectangle { radius: 10; color: window.panel; border.color: window.line }
        contentItem: Basic.ScrollView {
            clip: true
            contentWidth: availableWidth
            Basic.TextArea {
                text: backend.log
                textFormat: TextEdit.PlainText
                readOnly: true
                selectByMouse: true
                wrapMode: TextEdit.Wrap
                color: window.ink
                font.family: "monospace"
                font.pixelSize: 12
            }
        }
    }

    footer: Rectangle {
        implicitHeight: footerRow.implicitHeight + 20
        color: window.surface
        Rectangle { width: parent.width; height: 1; color: window.line }
        RowLayout {
            id: footerRow
            anchors.fill: parent
            anchors.margins: 10
            anchors.leftMargin: 16
            spacing: 8
            Rectangle {
                Layout.preferredWidth: 7
                Layout.preferredHeight: 7
                radius: 4
                color: backend.active ? window.stateColor(backend.syncState)
                                      : backend.canStart ? window.accent : window.secondary
            }
            Caption {
                Layout.fillWidth: true
                text: backend.status
                elide: Text.ElideRight
                maximumLineCount: 2
            }
            Action {
                text: qsTr("Preview")
                visible: !backend.active
                suggested: !backend.canStart
                enabled: window.canConfigure && window.hasPaths
                onClicked: if (backend.preview()) window.activity = true
            }
            Action {
                visible: backend.active || backend.canStart
                text: backend.active ? qsTr("Pause sync")
                    : (backend.approved ? qsTr("Start sync") : qsTr("Resume sync"))
                suggested: !backend.active
                enabled: !backend.busy
                onClicked: backend.active ? backend.stop() : backend.start()
            }
        }
    }

    Basic.Dialog {
        id: help
        anchors.centerIn: parent
        width: Math.min(window.width - 40, 390)
        modal: true
        title: qsTr("About ProtonDriveSync")
        standardButtons: Basic.Dialog.Close
        background: Rectangle { radius: 10; color: window.panel; border.color: window.line }
        contentItem: ColumnLayout {
            spacing: 12
            Caption {
                Layout.fillWidth: true
                text: tray.available
                      ? qsTr("Preview shows what will change before you start. Background sync continues after you close the window; closing hides the window to the taskbar tray icon.\n\nClick the tray icon to reopen, or press Ctrl+Q to quit the tray app.")
                      : qsTr("Preview shows what will change before you start. Background sync continues after you close the window. To pause it, use Pause sync.\n\nTab moves between controls. Press ? for help or Ctrl+Q to close the window.")
            }
            Action {
                text: qsTr("Support on Ko-fi ↗")
                quiet: true
                onClicked: backend.openSupport()
            }
        }
    }
}
