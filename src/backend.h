#pragma once

#include <QAbstractListModel>
#include <QByteArray>
#include <QJsonObject>
#include <QList>
#include <QObject>
#include <QPointer>
#include <QString>
#include <QTimer>
#include <QVariantMap>

#include <functional>

class QProcess;

struct ActivityItem {
    QString path;
    QString action;
    QString label;
    QString time;
    QString uid;
    bool folder = false;

    bool operator==(const ActivityItem &other) const
    {
        return path == other.path && action == other.action && label == other.label
            && time == other.time && uid == other.uid && folder == other.folder;
    }
    bool operator!=(const ActivityItem &other) const { return !(*this == other); }
};

class ActivityModel : public QAbstractListModel
{
    Q_OBJECT

public:
    enum Role {
        PathRole = Qt::UserRole + 1,
        ActionRole,
        LabelRole,
        TimeRole,
        UidRole,
        FolderRole,
    };

    explicit ActivityModel(QObject *parent = nullptr);

    int rowCount(const QModelIndex &parent = QModelIndex()) const override;
    QVariant data(const QModelIndex &index, int role = Qt::DisplayRole) const override;
    QHash<int, QByteArray> roleNames() const override;

    const QList<ActivityItem> &rows() const { return m_rows; }
    void setRows(QList<ActivityItem> rows);

private:
    QList<ActivityItem> m_rows;
};

class Backend : public QObject
{
    Q_OBJECT
    Q_PROPERTY(QString folder READ folder NOTIFY changed)
    Q_PROPERTY(QString folderName READ folderName NOTIFY changed)
    Q_PROPERTY(QString remote READ remote WRITE setRemote NOTIFY changed)
    Q_PROPERTY(QString status READ status NOTIFY changed)
    Q_PROPERTY(QString syncState READ syncState NOTIFY changed)
    Q_PROPERTY(int progressDone READ progressDone NOTIFY changed)
    Q_PROPERTY(int progressTotal READ progressTotal NOTIFY changed)
    Q_PROPERTY(QString log READ log NOTIFY changed)
    Q_PROPERTY(QAbstractItemModel *activityModel READ activityModel CONSTANT)
    Q_PROPERTY(QString connectionStatus READ connectionStatus NOTIFY changed)
    Q_PROPERTY(bool checkingConnection READ checkingConnection NOTIFY changed)
    Q_PROPERTY(bool connected READ connected NOTIFY changed)
    Q_PROPERTY(bool signingIn READ signingIn NOTIFY changed)
    Q_PROPERTY(bool busy READ busy NOTIFY changed)
    Q_PROPERTY(bool active READ active NOTIFY changed)
    Q_PROPERTY(bool approved READ approved NOTIFY changed)
    Q_PROPERTY(bool canStart READ canStart NOTIFY changed)
    Q_PROPERTY(bool propagateDeletions READ propagateDeletions WRITE setPropagateDeletions NOTIFY changed)
    Q_PROPERTY(QString ignorePatterns READ ignorePatterns WRITE setIgnorePatterns NOTIFY changed)

public:
    explicit Backend(bool startHidden = false, QObject *parent = nullptr);

    QString folder() const { return m_folder; }
    QString folderName() const;
    QString remote() const;
    QString status() const { return m_status; }
    QString syncState() const { return m_syncState; }
    int progressDone() const { return m_progressDone; }
    int progressTotal() const { return m_progressTotal; }
    QString log() const { return m_log; }
    QAbstractItemModel *activityModel() { return &m_activityModel; }
    QString connectionStatus() const { return m_connectionStatus; }
    bool checkingConnection() const { return m_checkingConnection; }
    bool connected() const { return m_connected; }
    bool signingIn() const { return !m_loginProcess.isNull(); }
    bool busy() const { return m_busy; }
    bool active() const { return m_active; }
    bool approved() const { return m_approved; }
    bool canStart() const;
    void setWindowVisible(bool visible);
    void setRemote(const QString &remote);
    bool propagateDeletions() const { return m_propagateDeletions; }
    void setPropagateDeletions(bool enabled);
    QString ignorePatterns() const { return m_ignorePatterns; }
    void setIgnorePatterns(const QString &patterns);

    Q_INVOKABLE void chooseFolder();
    Q_INVOKABLE void login();
    Q_INVOKABLE void cancelLogin();
    Q_INVOKABLE void checkConnection();
    Q_INVOKABLE bool preview();
    Q_INVOKABLE void start();
    Q_INVOKABLE void stop();
    Q_INVOKABLE void refresh();
    Q_INVOKABLE void openDrive(const QString &uid);
    Q_INVOKABLE void openDriveWeb();
    Q_INVOKABLE void openLocalFolder();
    Q_INVOKABLE void openSupport();
    Q_INVOKABLE void resetIgnorePatterns();

signals:
    void changed();

private slots:
    void folderResponse(uint response, const QVariantMap &results);

private:
    void disconnectFolderRequest();
    void loadPair();
    bool matchesSavedPair() const;
    void recordSavedPair();
    QString savePair() const;
    QString ensureAppImageService(bool *installed) const;
    void checkService(std::function<void(const QString &error)> done);
    void changeService(bool enable);
    void refresh(bool userInitiated);
    void readJournal(bool background = false, bool forceFull = false);
    void resetJournalState();
    void applyActivityBytes(const QByteArray &outBytes, const QByteArray &errBytes,
                            bool truncated, bool incremental);
    void setActivity(const QString &output);
    void updateRefreshInterval();
    void finish(const QString &status);

    QString m_folder;
    QString m_remote;
    QString m_ignorePatterns;
    QString m_savedFolder;
    QString m_savedRemote;
    QString m_savedIgnorePatterns;
    bool m_savedPropagateDeletions = true;
    bool m_hasSavedPair = false;
    QString m_status;
    QString m_syncState = QStringLiteral("stopped");
    int m_progressDone = 0;
    int m_progressTotal = 0;
    QString m_log;
    ActivityModel m_activityModel;
    QString m_journalCursor;
    QJsonObject m_lastMatchedStatus;
    QJsonObject m_lastFallbackStatus;
    bool m_hasMatchedStatus = false;
    bool m_hasFallbackStatus = false;
    bool m_sawAnyInvocation = false;
    bool m_loadedFullHistory = false;
    bool m_readHistory = false;
    bool m_showingPreview = false;
    bool m_windowVisible = true;
    QString m_connectionStatus;
    bool m_checkingConnection = false;
    bool m_connected = false;
    QPointer<QProcess> m_loginProcess;
    bool m_loginCancelled = false;
    QString m_requestPath;
    QByteArray m_serviceState;
    QByteArray m_serviceSubState;
    QString m_invocationId;
    QTimer m_refreshTimer;
    bool m_busy = false;
    bool m_refreshing = false;
    bool m_active = false;
    bool m_approved = false;
    bool m_propagateDeletions = true;
};
