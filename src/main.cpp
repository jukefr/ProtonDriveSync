#include <QApplication>
#include <QDBusConnection>
#include <QDBusInterface>
#include <QIcon>
#include <QPointer>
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
    app.setApplicationVersion("0.4.0");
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
    app.setQuitOnLastWindowClosed(!tray.available() && !startInTray);
    QQmlApplicationEngine engine;
    engine.rootContext()->setContextProperty("theme", &theme);
    engine.rootContext()->setContextProperty("backend", &backend);
    engine.rootContext()->setContextProperty("tray", &tray);
    engine.load(QUrl("qrc:/Main.qml"));
    if (engine.rootObjects().isEmpty())
        return 1;
    QPointer<QWindow> window = qobject_cast<QWindow *>(engine.rootObjects().constFirst());
    QObject::connect(&tray, &TrayController::availableChanged, &app, [&app, &tray] {
        app.setQuitOnLastWindowClosed(!tray.available());
    });
    QObject::connect(&tray, &TrayController::trayWaitTimedOut, &app, [&app, &tray, window, startInTray] {
        if (!tray.available() && startInTray) {
            app.setQuitOnLastWindowClosed(true);
            if (!window || !window->isVisible())
                app.quit();
        }
    });
    if (window) {
        tray.setWindow(window);
        if (!startInTray)
            window->show();
    }
    return app.exec();
}
