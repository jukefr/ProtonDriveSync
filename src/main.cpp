#include <QApplication>
#include <QDBusConnection>
#include <QDBusInterface>
#include <QIcon>
#include <QPointer>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickWindow>
#include <QSGRendererInterface>
#include <QWindow>
#include <memory>
#include "backend.h"
#include "theme.h"
#include "tray.h"

int main(int argc, char **argv) {
    // Use Qt Quick's software renderer unless overridden so the tray popover
    // never loads Mesa/OpenGL/LLVM drivers or GPU shader threads.
    if (!qEnvironmentVariableIsSet("QSG_RHI_BACKEND") && !qEnvironmentVariableIsSet("QT_QUICK_BACKEND"))
        QQuickWindow::setGraphicsApi(QSGRendererInterface::Software);

    QApplication app(argc, argv);
    app.setApplicationName("ProtonDriveSync");
    app.setApplicationDisplayName("ProtonDriveSync");
    app.setApplicationVersion("0.4.3");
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

    Theme theme;
    Backend backend(startInTray);
    TrayController tray(&backend);
    if (bus.isConnected())
        bus.registerObject(QStringLiteral("/App"), &tray, QDBusConnection::ExportScriptableSlots);
    app.setQuitOnLastWindowClosed(!tray.available() && !startInTray);

    std::unique_ptr<QQmlApplicationEngine> engine;
    QPointer<QWindow> window;
    auto ensureWindow = [&]() -> QWindow * {
        if (window)
            return window;
        engine = std::make_unique<QQmlApplicationEngine>();
        engine->rootContext()->setContextProperty("theme", &theme);
        engine->rootContext()->setContextProperty("backend", &backend);
        engine->rootContext()->setContextProperty("tray", &tray);
        engine->load(QUrl("qrc:/Main.qml"));
        if (engine->rootObjects().isEmpty()) {
            engine.reset();
            return nullptr;
        }
        window = qobject_cast<QWindow *>(engine->rootObjects().constFirst());
        if (window)
            tray.setWindow(window);
        return window;
    };
    tray.setWindowFactory(ensureWindow);

    QObject::connect(&tray, &TrayController::availableChanged, &app, [&app, &tray] {
        app.setQuitOnLastWindowClosed(!tray.available());
    });
    QObject::connect(&tray, &TrayController::trayWaitTimedOut, &app, [&app, &tray, &window, startInTray] {
        if (!tray.available() && startInTray) {
            app.setQuitOnLastWindowClosed(true);
            if (!window || !window->isVisible())
                app.quit();
        }
    });
    if (!startInTray) {
        if (!ensureWindow())
            return 1;
        window->show();
    }
    return app.exec();
}
