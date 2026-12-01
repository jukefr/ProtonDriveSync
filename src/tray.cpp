#include "tray.h"
#include "backend.h"

#include <QAction>
#include <QCoreApplication>
#include <QCursor>
#include <QDBusConnection>
#include <QDBusServiceWatcher>
#include <QGuiApplication>
#include <QIcon>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QMenu>
#include <QPainter>
#include <QPainterPath>
#include <QPixmap>
#include <QProcess>
#include <QProcessEnvironment>
#include <QQuickWindow>
#include <QScreen>
#include <QSize>
#include <QTimer>
#include <QWindow>

#include <functional>
#include <memory>

namespace {
QProcessEnvironment cleanHostEnv()
{
    auto env = QProcessEnvironment::systemEnvironment();
    if (!env.contains(QStringLiteral("PROTONDRIVESYNC_APPIMAGE_ENV")))
        return env;
    const auto restore = [&env](const QString &name, const QString &saved) {
        if (env.contains(saved) && !env.value(saved).isEmpty())
            env.insert(name, env.value(saved));
        else
            env.remove(name);
    };
    restore(QStringLiteral("LD_LIBRARY_PATH"), QStringLiteral("PROTONDRIVESYNC_ORIG_LD_LIBRARY_PATH"));
    restore(QStringLiteral("QT_PLUGIN_PATH"), QStringLiteral("PROTONDRIVESYNC_ORIG_QT_PLUGIN_PATH"));
    restore(QStringLiteral("QML2_IMPORT_PATH"), QStringLiteral("PROTONDRIVESYNC_ORIG_QML2_IMPORT_PATH"));
    restore(QStringLiteral("QML_IMPORT_PATH"), QStringLiteral("PROTONDRIVESYNC_ORIG_QML_IMPORT_PATH"));
    return env;
}

void runHyprctlAsync(QObject *owner, const QStringList &args,
                     std::function<void(bool ok, const QByteArray &out, int exitCode)> done = {})
{
    auto *proc = new QProcess(owner);
    proc->setProcessEnvironment(cleanHostEnv());
    proc->setStandardInputFile(QProcess::nullDevice());
    auto finished = std::make_shared<bool>(false);
    auto finish = [proc, finished, done = std::move(done)](bool ok, const QByteArray &out, int code) {
        if (*finished)
            return;
        *finished = true;
        proc->deleteLater();
        if (done)
            done(ok, out, code);
    };
    QObject::connect(proc, &QProcess::errorOccurred, owner,
                     [finish](QProcess::ProcessError error) {
        if (error == QProcess::FailedToStart)
            finish(false, {}, -1);
    });
    QObject::connect(proc, &QProcess::finished, owner,
                     [proc, finish](int exitCode, QProcess::ExitStatus status) {
        finish(status == QProcess::NormalExit, proc->readAllStandardOutput(), exitCode);
    });
    QTimer::singleShot(1500, proc, [proc, finish] {
        if (proc->state() != QProcess::NotRunning) {
            proc->kill();
            finish(false, {}, -1);
        }
    });
    proc->start(QStringLiteral("hyprctl"), args);
}

QSize monitorLogicalSize(const QJsonObject &mon)
{
    const double sc = mon.value("scale").toDouble(1.0) > 0 ? mon.value("scale").toDouble(1.0) : 1.0;
    const int rawW = mon.value("width").toInt();
    const int rawH = mon.value("height").toInt();
    // Odd Wayland wl_output_transform values (90/270 deg, including flipped) swap width and height.
    const bool rotated = (mon.value("transform").toInt(0) % 2) != 0;
    return QSize(qRound((rotated ? rawH : rawW) / sc),
                 qRound((rotated ? rawW : rawH) / sc));
}
}

TrayController::TrayController(Backend *backend, QObject *parent)
    : QObject(parent), m_backend(backend)
{
    tryInitTray();
    if (!m_available) {
        auto bus = QDBusConnection::sessionBus();
        if (bus.isConnected()) {
            m_trayWatcher = new QDBusServiceWatcher(
                QStringLiteral("org.kde.StatusNotifierWatcher"), bus,
                QDBusServiceWatcher::WatchForRegistration, this);
            connect(m_trayWatcher, &QDBusServiceWatcher::serviceRegistered, this, [this] {
                QTimer::singleShot(100, this, &TrayController::tryInitTray);
            });
        }
        m_retryTimer = new QTimer(this);
        m_retryTimer->setInterval(1000);
        connect(m_retryTimer, &QTimer::timeout, this, [this] {
            tryInitTray();
            if (m_available)
                return;
            if (++m_retryAttempts >= 30) {
                m_retryTimer->stop();
                emit trayWaitTimedOut();
            }
        });
        m_retryTimer->start();
    }
}

void TrayController::tryInitTray()
{
    if (m_available || !QSystemTrayIcon::isSystemTrayAvailable())
        return;
    initTray();
    if (m_retryTimer) {
        m_retryTimer->stop();
        m_retryTimer->deleteLater();
        m_retryTimer = nullptr;
    }
    if (m_trayWatcher) {
        m_trayWatcher->deleteLater();
        m_trayWatcher = nullptr;
    }
    emit availableChanged();
}

void TrayController::initTray()
{
    m_available = true;
    m_menu = new QMenu();
    m_statusAction = m_menu->addAction(tr("Checking…"));
    m_statusAction->setEnabled(false);
    m_menu->addSeparator();

    auto *openAction = m_menu->addAction(tr("Open ProtonDriveSync"));
    connect(openAction, &QAction::triggered, this, &TrayController::showWindow);

    m_folderAction = m_menu->addAction(tr("Open local folder"));
    connect(m_folderAction, &QAction::triggered, m_backend, &Backend::openLocalFolder);

    auto *webAction = m_menu->addAction(tr("Open Proton Drive"));
    connect(webAction, &QAction::triggered, m_backend, &Backend::openDriveWeb);

    m_menu->addSeparator();
    m_toggleSyncAction = m_menu->addAction(tr("Pause sync"));
    connect(m_toggleSyncAction, &QAction::triggered, this, [this] {
        if (m_backend->active()) {
            m_backend->stop();
        } else if (m_backend->canStart()) {
            m_backend->start();
        } else {
            showWindow();
        }
    });

    m_menu->addSeparator();
    auto *quitAction = m_menu->addAction(tr("Quit"));
    connect(quitAction, &QAction::triggered, qApp, &QCoreApplication::quit);

    m_tray = new QSystemTrayIcon(this);
    m_tray->setContextMenu(m_menu);
    connect(m_tray, &QSystemTrayIcon::activated, this, &TrayController::onActivated);
    connect(m_backend, &Backend::changed, this, &TrayController::syncStateChanged);

    syncStateChanged();
    m_tray->show();
}

TrayController::~TrayController()
{
    if (m_tray)
        m_tray->hide();
    delete m_menu;
}

void TrayController::setWindow(QWindow *window)
{
    m_window = window;
    if (m_window) {
        if (m_backend)
            m_backend->setWindowVisible(m_window->isVisible());
        connect(m_window, &QWindow::visibleChanged, this, [this](bool visible) {
            if (m_backend)
                m_backend->setWindowVisible(visible);
            if (!visible) {
                if (auto *quickWindow = qobject_cast<QQuickWindow *>(m_window.data()))
                    quickWindow->releaseResources();
            }
        });
    }
}

void TrayController::setWindowFactory(std::function<QWindow *()> factory)
{
    m_windowFactory = std::move(factory);
}

void TrayController::showWindow()
{
    if (!m_window && m_windowFactory)
        m_windowFactory();
    if (!m_window)
        return;
    const int seq = ++m_positionSeq;
    const bool isHyprland = !qEnvironmentVariableIsEmpty("HYPRLAND_INSTANCE_SIGNATURE");
    if (!isHyprland) {
        positionNearTray();
        m_window->show();
        m_window->raise();
        m_window->requestActivate();
        return;
    }
    runHyprctlAsync(this, {QStringLiteral("-j"), QStringLiteral("cursorpos")},
                    [this, seq](bool ok, const QByteArray &out, int) {
        if (m_positionSeq != seq || !m_window || !m_window->isVisible())
            return;
        int cx = -1, cy = -1;
        if (ok) {
            const auto obj = QJsonDocument::fromJson(out).object();
            if (obj.contains("x") && obj.contains("y")) {
                cx = obj.value("x").toInt();
                cy = obj.value("y").toInt();
            }
        }
        positionOnHyprland(cx, cy, 0, seq);
    });
    m_window->show();
    m_window->raise();
    m_window->requestActivate();
}

void TrayController::positionNearTray()
{
    if (!m_window)
        return;
    const QRect trayRect = m_tray ? m_tray->geometry() : QRect();
    const QPoint anchor = trayRect.isValid() && !trayRect.isEmpty() ? trayRect.center() : QCursor::pos();
    QScreen *screen = QGuiApplication::screenAt(anchor);
    if (!screen)
        screen = QGuiApplication::primaryScreen();
    if (!screen)
        return;

    const QRect avail = screen->availableGeometry();
    const int w = m_window->width() > 0 ? m_window->width() : 400;
    const int h = m_window->height() > 0 ? m_window->height() : 580;
    constexpr int margin = 8;

    const int minX = avail.left() + margin;
    const int maxX = qMax(minX, avail.right() - w - margin);
    const int minY = avail.top() + margin;
    const int maxY = qMax(minY, avail.bottom() - h - margin);
    const int x = qBound(minX, anchor.x() - w / 2, maxX);
    int y = (anchor.y() < avail.top() + avail.height() / 2) ? minY : maxY;
    y = qBound(minY, y, maxY);
    m_window->setPosition(x, y);
}

void TrayController::positionOnHyprland(int cx, int cy, int attempt, int seq)
{
    if (m_positionSeq != seq || !m_window || !m_window->isVisible())
        return;

    // Locate our Hyprland client address by PID (retry briefly while Wayland maps the surface).
    runHyprctlAsync(this, {QStringLiteral("-j"), QStringLiteral("clients")},
                    [this, cx, cy, attempt, seq](bool ok, const QByteArray &clientsOut, int) {
        if (!ok || m_positionSeq != seq || !m_window || !m_window->isVisible())
            return;
        QString addr;
        bool isFloating = false;
        const qint64 myPid = QCoreApplication::applicationPid();
        for (const auto &val : QJsonDocument::fromJson(clientsOut).array()) {
            const auto obj = val.toObject();
            if (obj.value("pid").toVariant().toLongLong() == myPid) {
                addr = obj.value("address").toString();
                isFloating = obj.value("floating").toBool();
                break;
            }
        }
        if (addr.isEmpty()) {
            if (attempt < 25) {
                QTimer::singleShot(15, this, [this, cx, cy, attempt, seq] {
                    positionOnHyprland(cx, cy, attempt + 1, seq);
                });
            }
            return;
        }

        // Read monitor geometry & reserved taskbar margins, preferring the monitor containing the click.
        runHyprctlAsync(this, {QStringLiteral("-j"), QStringLiteral("monitors")},
                        [this, cx, cy, seq, addr, isFloating](bool monOk, const QByteArray &monOut, int) {
            if (!monOk || m_positionSeq != seq || !m_window || !m_window->isVisible())
                return;
            QJsonObject mon;
            QJsonObject focusedMon;
            const auto mons = QJsonDocument::fromJson(monOut).array();
            for (const auto &val : mons) {
                const auto obj = val.toObject();
                if (obj.value("focused").toBool())
                    focusedMon = obj;
                if (cx >= 0 && cy >= 0) {
                    const int ox = obj.value("x").toInt();
                    const int oy = obj.value("y").toInt();
                    const QSize sz = monitorLogicalSize(obj);
                    if (cx >= ox && cx < ox + sz.width() && cy >= oy && cy < oy + sz.height()) {
                        mon = obj;
                        break;
                    }
                }
            }
            if (mon.isEmpty())
                mon = !focusedMon.isEmpty() ? focusedMon : (mons.isEmpty() ? QJsonObject() : mons.first().toObject());
            if (mon.isEmpty())
                return;

            const int mx = mon.value("x").toInt();
            const int my = mon.value("y").toInt();
            const QSize logical = monitorLogicalSize(mon);
            const int mw = logical.width();
            const int mh = logical.height();
            const auto res = mon.value("reserved").toArray();
            const int rLeft = res.size() > 0 ? res[0].toInt() : 0;
            const int rTop = res.size() > 1 ? res[1].toInt() : 0;
            const int rRight = res.size() > 2 ? res[2].toInt() : 0;
            const int rBottom = res.size() > 3 ? res[3].toInt() : 0;

            const int w = 400;
            const int h = 580;
            constexpr int margin = 8;
            const int availLeft = mx + rLeft + margin;
            const int availRight = mx + mw - rRight - margin;
            const int availTop = my + rTop + margin;
            const int availBottom = my + mh - rBottom - margin;

            int anchorX = cx;
            int anchorY = cy;
            if (anchorX < 0 || anchorY < 0) {
                anchorX = availRight - w / 2;
                anchorY = availTop;
            }

            const int x = qBound(availLeft, anchorX - w / 2, qMax(availLeft, availRight - w));
            const int y = (anchorY < my + mh / 2) ? availTop : qMax(availTop, availBottom - h);

            const auto target = QStringLiteral("address:%1").arg(addr);
            // Hyprland 0.56+ uses Lua dispatchers via `hyprctl eval`.
            const auto lua = QStringLiteral(
                "hl.dispatch(hl.dsp.window.float(\"%1\", true)); "
                "hl.dispatch(hl.dsp.window.resize({ x = %2, y = %3, exact = true, window = \"%1\" })); "
                "hl.dispatch(hl.dsp.window.move({ x = %4, y = %5, exact = true, window = \"%1\" })); "
                "hl.dispatch(hl.dsp.window.bring_to_top(\"%1\"))")
                .arg(target).arg(w).arg(h).arg(x).arg(y);
            runHyprctlAsync(this, {QStringLiteral("eval"), lua},
                            [this, seq, isFloating, target, w, h, x, y](bool evalOk, const QByteArray &evalOut, int evalCode) {
                if (m_positionSeq != seq || (evalOk && evalCode == 0 && !evalOut.startsWith("error:")))
                    return;
                // Fallback for older Hyprland (< 0.56) string dispatchers.
                QStringList batch;
                if (!isFloating)
                    batch << QStringLiteral("dispatch setfloating %1").arg(target);
                batch << QStringLiteral("dispatch resizewindowpixel exact %1 %2,%3").arg(w).arg(h).arg(target);
                batch << QStringLiteral("dispatch movewindowpixel exact %1 %2,%3").arg(x).arg(y).arg(target);
                batch << QStringLiteral("dispatch focuswindow %1").arg(target);
                runHyprctlAsync(this, {QStringLiteral("--batch"), batch.join(QStringLiteral("; "))});
            });
        });
    });
}

void TrayController::toggleWindow()
{
    if (!m_window || !m_window->isVisible()) {
        showWindow();
        return;
    }
    const bool isHyprland = !qEnvironmentVariableIsEmpty("HYPRLAND_INSTANCE_SIGNATURE");
    if (!isHyprland) {
        ++m_positionSeq;
        m_window->hide();
        return;
    }
    const int seq = ++m_positionSeq;
    runHyprctlAsync(this, {QStringLiteral("-j"), QStringLiteral("activeworkspace")},
                    [this, seq](bool wsOk, const QByteArray &wsOut, int) {
        if (m_positionSeq != seq || !m_window || !m_window->isVisible())
            return;
        if (!wsOk) {
            m_window->hide();
            return;
        }
        const int activeWs = QJsonDocument::fromJson(wsOut).object().value("id").toInt(-1);
        if (activeWs < 0) {
            m_window->hide();
            return;
        }
        runHyprctlAsync(this, {QStringLiteral("-j"), QStringLiteral("clients")},
                        [this, seq, activeWs](bool clOk, const QByteArray &clOut, int) {
            if (m_positionSeq != seq || !m_window || !m_window->isVisible())
                return;
            bool onOtherWorkspace = false;
            if (clOk) {
                const qint64 myPid = QCoreApplication::applicationPid();
                for (const auto &val : QJsonDocument::fromJson(clOut).array()) {
                    const auto obj = val.toObject();
                    if (obj.value("pid").toVariant().toLongLong() == myPid) {
                        const int clientWs = obj.value("workspace").toObject().value("id").toInt(activeWs);
                        onOtherWorkspace = (clientWs != activeWs);
                        break;
                    }
                }
            }
            if (onOtherWorkspace) {
                m_window->hide();
                showWindow();
            } else {
                m_window->hide();
            }
        });
    });
}

void TrayController::onActivated(QSystemTrayIcon::ActivationReason reason)
{
    if (reason == QSystemTrayIcon::Trigger || reason == QSystemTrayIcon::DoubleClick)
        toggleWindow();
}

void TrayController::syncStateChanged()
{
    if (!m_tray || !m_backend)
        return;

    const auto state = m_backend->syncState();
    const int total = m_backend->progressTotal();
    const int done = m_backend->progressDone();
    // Quantize progress icon updates to 5% steps to keep tray redraws lightweight.
    const int pct = (state == QStringLiteral("syncing") && total > 0)
        ? qBound(0, (done * 100) / total, 100)
        : -1;
    const int bucket = pct >= 0 ? (pct / 5) * 5 : -1;
    const auto iconKey = QStringLiteral("%1:%2").arg(state).arg(bucket);
    if (iconKey != m_lastIconKey) {
        m_lastIconKey = iconKey;
        m_tray->setIcon(makeIcon(state, pct));
    }

    const auto statusText = m_backend->status();
    m_tray->setToolTip(QStringLiteral("ProtonDriveSync — %1").arg(statusText));
    m_statusAction->setText(statusText);
    m_folderAction->setEnabled(!m_backend->folder().isEmpty());
    m_toggleSyncAction->setEnabled(!m_backend->busy());
    m_toggleSyncAction->setText(m_backend->active()
        ? tr("Pause sync")
        : (m_backend->canStart() ? tr("Resume sync") : tr("Open to start sync")));
}

QIcon TrayController::makeIcon(const QString &syncState, int progressPct)
{
    QIcon icon;
    for (int size : {16, 22, 24, 32, 48, 64, 128}) {
        QPixmap pix(size, size);
        pix.fill(Qt::transparent);

        QPainter p(&pix);
        p.setRenderHint(QPainter::Antialiasing, true);

        const qreal s = size;
        const bool muted = (syncState == QStringLiteral("stopped"));

        // Full-bleed geometric folder silhouette (fills ~92% of icon box for crisp panel presence)
        const qreal l = s * 0.04;
        const qreal r = s * 0.96;
        const qreal t = s * 0.12;
        const qreal b = s * 0.88;
        const qreal rad = s * 0.11;
        const qreal tabRight = s * 0.44;
        const qreal tabBottom = s * 0.26;

        QPainterPath folder;
        folder.moveTo(l + rad, t);
        folder.lineTo(tabRight - rad * 0.6, t);
        folder.quadTo(tabRight, t, tabRight + rad * 0.5, t + (tabBottom - t) * 0.55);
        folder.lineTo(tabRight + s * 0.08, tabBottom);
        folder.lineTo(r - rad, tabBottom);
        folder.quadTo(r, tabBottom, r, tabBottom + rad);
        folder.lineTo(r, b - rad);
        folder.quadTo(r, b, r - rad, b);
        folder.lineTo(l + rad, b);
        folder.quadTo(l, b, l, b - rad);
        folder.lineTo(l, t + rad);
        folder.quadTo(l, t, l + rad, t);
        folder.closeSubpath();

        p.setPen(Qt::NoPen);
        p.setBrush(muted ? QColor("#9ca3af") : QColor("#f5f5f7"));
        p.drawPath(folder);

        // Subtle Proton-style diagonal fold accent on the folder body
        if (!muted) {
            p.save();
            p.setClipPath(folder);
            QPainterPath fold;
            fold.moveTo(l, tabBottom + s * 0.05);
            fold.lineTo(r, tabBottom + s * 0.05);
            fold.lineTo(r, b);
            fold.lineTo(l, b);
            fold.closeSubpath();
            p.setBrush(QColor("#e5e7eb"));
            p.drawPath(fold);
            p.restore();
        }

        // Status badge in bottom-right with a true transparent cutout
        QColor badgeColor("#71717a");
        if (syncState == QStringLiteral("current"))
            badgeColor = QColor("#22c55e");
        else if (syncState == QStringLiteral("checking") || syncState == QStringLiteral("syncing"))
            badgeColor = QColor("#8b5cf6");
        else if (syncState == QStringLiteral("held"))
            badgeColor = QColor("#f59e0b");
        else if (syncState == QStringLiteral("retrying") || syncState == QStringLiteral("error"))
            badgeColor = QColor("#ef4444");

        const qreal br = s * 0.26;
        const QPointF bc(s * 0.72, s * 0.72);

        p.save();
        p.setCompositionMode(QPainter::CompositionMode_Clear);
        p.setBrush(Qt::transparent);
        p.drawEllipse(bc, br + s * 0.06, br + s * 0.06);
        p.restore();

        p.setBrush(badgeColor);
        p.drawEllipse(bc, br, br);

        QPen glyphPen(Qt::white, qMax(1.6, s * 0.075), Qt::SolidLine, Qt::RoundCap, Qt::RoundJoin);
        if (syncState == QStringLiteral("held"))
            glyphPen.setColor(QColor("#111111"));
        p.setPen(glyphPen);
        p.setBrush(Qt::NoBrush);

        if (syncState == QStringLiteral("current")) {
            QPainterPath check;
            check.moveTo(bc.x() - br * 0.42, bc.y() + br * 0.04);
            check.lineTo(bc.x() - br * 0.10, bc.y() + br * 0.36);
            check.lineTo(bc.x() + br * 0.44, bc.y() - br * 0.32);
            p.drawPath(check);
        } else if (syncState == QStringLiteral("syncing") && progressPct >= 0) {
            // Draw radial progress arc from 12 o'clock clockwise
            QRectF arcRect(bc.x() - br * 0.52, bc.y() - br * 0.52, br * 1.04, br * 1.04);
            QPen trackPen(QColor(255, 255, 255, 70), qMax(1.6, s * 0.08));
            p.setPen(trackPen);
            p.drawEllipse(arcRect);
            QPen fillPen(Qt::white, qMax(1.6, s * 0.08), Qt::SolidLine, Qt::RoundCap);
            p.setPen(fillPen);
            const int span = -qMax(15, (progressPct * 360) / 100) * 16;
            p.drawArc(arcRect, 90 * 16, span);
        } else if (syncState == QStringLiteral("checking") || syncState == QStringLiteral("syncing")) {
            p.drawArc(QRectF(bc.x() - br * 0.44, bc.y() - br * 0.44, br * 0.88, br * 0.88), 35 * 16, 250 * 16);
        } else if (syncState == QStringLiteral("held")) {
            p.drawLine(QPointF(bc.x(), bc.y() - br * 0.40), QPointF(bc.x(), bc.y() + br * 0.06));
            p.drawPoint(QPointF(bc.x(), bc.y() + br * 0.38));
        } else if (syncState == QStringLiteral("retrying") || syncState == QStringLiteral("error")) {
            p.drawLine(QPointF(bc.x() - br * 0.32, bc.y() - br * 0.32), QPointF(bc.x() + br * 0.32, bc.y() + br * 0.32));
            p.drawLine(QPointF(bc.x() + br * 0.32, bc.y() - br * 0.32), QPointF(bc.x() - br * 0.32, bc.y() + br * 0.32));
        } else {
            p.drawLine(QPointF(bc.x() - br * 0.22, bc.y() - br * 0.34), QPointF(bc.x() - br * 0.22, bc.y() + br * 0.34));
            p.drawLine(QPointF(bc.x() + br * 0.22, bc.y() - br * 0.34), QPointF(bc.x() + br * 0.22, bc.y() + br * 0.34));
        }

        icon.addPixmap(pix);
    }
    return icon;
}
