#pragma once

#include <QObject>
#include <QPointer>
#include <QSystemTrayIcon>

class Backend;
class QAction;
class QMenu;
class QWindow;

class TrayController : public QObject
{
    Q_OBJECT
    Q_PROPERTY(bool available READ available CONSTANT)

public:
    explicit TrayController(Backend *backend, QObject *parent = nullptr);
    ~TrayController() override;

    bool available() const { return m_available; }
    void setWindow(QWindow *window);

public slots:
    void showWindow();
    void toggleWindow();

private slots:
    void syncStateChanged();
    void onActivated(QSystemTrayIcon::ActivationReason reason);

private:
    static QIcon makeIcon(const QString &syncState, int progressPct = -1);
    void positionNearTray();
    void positionOnHyprland(int cx, int cy, int attempt = 0);

    Backend *m_backend = nullptr;
    QPointer<QWindow> m_window;
    bool m_available = false;
    QSystemTrayIcon *m_tray = nullptr;
    QMenu *m_menu = nullptr;
    QAction *m_statusAction = nullptr;
    QAction *m_folderAction = nullptr;
    QAction *m_toggleSyncAction = nullptr;
    QString m_lastIconKey;
};
