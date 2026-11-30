#include "tray.h"
#include "backend.h"

#include <QAction>
#include <QCoreApplication>
#include <QIcon>
#include <QMenu>
#include <QPainter>
#include <QPainterPath>
#include <QPixmap>
#include <QWindow>

TrayController::TrayController(Backend *backend, QObject *parent)
    : QObject(parent), m_backend(backend)
{
    m_available = QSystemTrayIcon::isSystemTrayAvailable();
    if (!m_available)
        return;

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
        } else if (m_backend->approved()) {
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
}

void TrayController::showWindow()
{
    if (!m_window)
        return;
    m_window->show();
    m_window->raise();
    m_window->requestActivate();
}

void TrayController::toggleWindow()
{
    if (!m_window)
        return;
    if (m_window->isVisible())
        m_window->hide();
    else
        showWindow();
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
    m_toggleSyncAction->setText(m_backend->active() ? tr("Pause sync") : tr("Resume sync"));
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
