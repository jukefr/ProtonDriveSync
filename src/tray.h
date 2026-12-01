#pragma once

#include <QObject>
#include <QPointer>
#include <QSystemTrayIcon>

#include <functional>

class Backend;
class QAction;
class QDBusServiceWatcher;
class QMenu;
class QTimer;
class QWindow;

class TrayController : public QObject
{
    Q_OBJECT
    Q_PROPERTY(bool available READ available NOTIFY availableChanged)

public:
    explicit TrayController(Backend *backend, QObject *parent = nullptr);
    ~TrayController() override;

    bool available() const { return m_available; }
    void setWindow(QWindow *window);
    void setWindowFactory(std::function<QWindow *()> factory);

signals:
    void availableChanged();
    void trayWaitTimedOut();

public slots:
    Q_SCRIPTABLE void showWindow();
    Q_SCRIPTABLE void toggleWindow();

private slots:
    void syncStateChanged();
    void onActivated(QSystemTrayIcon::ActivationReason reason);
    void tryInitTray();

private:
    void initTray();
    static QIcon makeIcon(const QString &syncState, int progressPct = -1);
    void positionNearTray();
    void positionOnHyprland(int cx, int cy, int attempt, int seq);

    Backend *m_backend = nullptr;
    QPointer<QWindow> m_window;
    std::function<QWindow *()> m_windowFactory;
    bool m_available = false;
    int m_retryAttempts = 0;
    int m_positionSeq = 0;
    QTimer *m_retryTimer = nullptr;
    QDBusServiceWatcher *m_trayWatcher = nullptr;
    QSystemTrayIcon *m_tray = nullptr;
    QMenu *m_menu = nullptr;
    QAction *m_statusAction = nullptr;
    QAction *m_folderAction = nullptr;
    QAction *m_toggleSyncAction = nullptr;
    QString m_lastIconKey;
};
