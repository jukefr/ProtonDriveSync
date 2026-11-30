#include <QApplication>
#include <QDBusConnection>
#include <QDBusInterface>
#include <QIcon>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickStyle>
#include <QWindow>
#include "backend.h"
#include "theme.h"
#include "tray.h"

int main(int argc, char **argv) {
    QApplication app(argc, argv);
    app.setApplicationName("ProtonDriveSync");
    app.setApplicationDisplayName("ProtonDriveSync");
    app.setApplicationVersion("0.3.0");
    app.setDesktopFileName("protondrivesync");
    app.setWindowIcon(QIcon::fromTheme("protondrivesync"));

    const bool startInTray = app.arguments().contains(QStringLiteral("--tray"));
    const auto busName = QStringLiteral("org.protondrivesync.App");
    auto bus = QDBusConnection::sessionBus();
    if (bus.isConnected() && !bus.registerService(busName)) {
        if (!startInTray) {
            QDBusInterface existing(busName, QStringLiteral("/App"), QString(), bus);
            existing.call(QStringLiteral("showWindow"));
        }
        return 0;
    }

    QQuickStyle::setStyle("Material");
    Theme theme;
    Backend backend;
    TrayController tray(&backend);
    if (bus.isConnected())
        bus.registerObject(QStringLiteral("/App"), &tray, QDBusConnection::ExportScriptableSlots | QDBusConnection::ExportAllSlots);
    app.setQuitOnLastWindowClosed(!tray.available());
    QQmlApplicationEngine engine;
    engine.rootContext()->setContextProperty("theme", &theme);
    engine.rootContext()->setContextProperty("backend", &backend);
    engine.rootContext()->setContextProperty("tray", &tray);
    engine.load(QUrl("qrc:/Main.qml"));
    if (engine.rootObjects().isEmpty())
        return 1;
    if (auto *window = qobject_cast<QWindow *>(engine.rootObjects().constFirst())) {
        tray.setWindow(window);
        if (tray.available() && startInTray)
            window->hide();
    }
    return app.exec();
}
