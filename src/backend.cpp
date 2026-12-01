#include "backend.h"

#include <QDBusConnection>
#include <QDBusMessage>
#include <QDBusObjectPath>
#include <QDBusPendingCallWatcher>
#include <QDBusPendingReply>
#include <QDBusServiceWatcher>
#include <QDateTime>
#include <QDesktopServices>
#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLocale>
#include <QProcess>
#include <QProcessEnvironment>
#include <QRegularExpression>
#include <QSaveFile>
#include <QSet>
#include <QStandardPaths>
#include <QUrl>
#include <QUuid>

#include <algorithm>
#include <memory>
#include <utility>

#if defined(__GLIBC__)
#include <malloc.h>
#endif

namespace {
constexpr auto portal = "org.freedesktop.portal.Desktop";
constexpr auto portalPath = "/org/freedesktop/portal/desktop";
constexpr auto requestInterface = "org.freedesktop.portal.Request";
constexpr auto service = "protondrivesync.service";
const auto drivePrefix = QStringLiteral("/my-files/");
constexpr qsizetype logLimit = 4 * 1024 * 1024;
constexpr qsizetype detailByteLimit = 64 * 1024;
constexpr qsizetype maxActivityRows = 1000;
constexpr char activityPrefix[] = "@protondrivesync ";

void trimProcessMemory()
{
#if defined(__GLIBC__)
    malloc_trim(0);
#endif
}

QStringList defaultIgnorePatterns()
{
    return {
        QStringLiteral(".git"), QStringLiteral(".ssh"), QStringLiteral(".gnupg"),
        QStringLiteral("node_modules"), QStringLiteral(".venv"), QStringLiteral(".next"),
        QStringLiteral(".nuxt"), QStringLiteral(".svelte-kit"), QStringLiteral(".turbo"),
        QStringLiteral("__pycache__"), QStringLiteral(".cache"),
        QStringLiteral(".env"), QStringLiteral(".env.*"), QStringLiteral(".envrc"),
        QStringLiteral(".npmrc"), QStringLiteral(".netrc"), QStringLiteral(".pypirc"),
        QStringLiteral("*.pem"), QStringLiteral("*.key"), QStringLiteral("*.p12"),
        QStringLiteral("*.pfx"), QStringLiteral("*.kdbx"),
        QStringLiteral("id_rsa"), QStringLiteral("id_ed25519"),
        QStringLiteral("*.crdownload"), QStringLiteral("*.download"),
        QStringLiteral("*.partial"), QStringLiteral("*.part"),
        QStringLiteral("*.temp"), QStringLiteral("*.tmp"), QStringLiteral("*.~tmp"),
        QStringLiteral("~$*"), QStringLiteral(".~*"),
    };
}

QString patternError(const QString &text)
{
    if (text.isEmpty())
        return {};
    const auto patterns = text.split('\n');
    if (patterns.size() > 100)
        return Backend::tr("Use at most 100 ignore patterns.");
    for (const auto &pattern : patterns) {
        if (pattern.isEmpty() || pattern.size() > 255)
            return Backend::tr("Each ignore pattern must contain 1 to 255 characters; remove empty lines.");
        for (const auto ch : pattern) {
            if (ch == '/' || ch == '\\' || ch.category() == QChar::Other_Control)
                return Backend::tr("Ignore patterns cannot contain slashes, backslashes, or control characters.");
        }
    }
    return {};
}

bool validUid(const QString &uid)
{
    static const QRegularExpression pattern(QStringLiteral("\\A[A-Za-z0-9_=-]{1,256}~[A-Za-z0-9_=-]{1,256}\\z"));
    return pattern.match(uid).hasMatch();
}

QString activityLabel(const QString &action)
{
    if (action == "uploaded") return Backend::tr("Uploaded");
    if (action == "downloaded") return Backend::tr("Downloaded");
    if (action == "created") return Backend::tr("Folder created");
    if (action == "created-local") return Backend::tr("Folder created locally");
    if (action == "moved-drive") return Backend::tr("Moved in Drive");
    if (action == "moved-local") return Backend::tr("Moved locally");
    if (action == "conflict-copy") return Backend::tr("Saved conflict copy");
    if (action == "will-upload") return Backend::tr("Will upload");
    if (action == "will-download") return Backend::tr("Will download");
    if (action == "will-create") return Backend::tr("Will create folder");
    if (action == "will-create-local") return Backend::tr("Will create local folder");
    if (action == "will-move-drive") return Backend::tr("Will move in Drive");
    if (action == "will-move-local") return Backend::tr("Will move locally");
    if (action == "will-conflict-copy") return Backend::tr("Will save conflict copy");
    if (action == "current") return Backend::tr("Up to date");
    if (action == "skipped") return Backend::tr("Not synced");
    if (action == "conflict") return Backend::tr("Conflict held");
    if (action == "delete-conflict") return Backend::tr("Conflict: deleted vs. edited");
    if (action == "held-deletion") return Backend::tr("Deletion held");
    if (action == "will-trash-drive") return Backend::tr("Will move to Drive Trash");
    if (action == "will-trash-local") return Backend::tr("Will move to local recovery");
    if (action == "trashed-drive") return Backend::tr("Moved to Drive Trash");
    if (action == "trashed-local") return Backend::tr("Moved to local recovery");
    if (action == "error") return Backend::tr("Transfer failed");
    return {};
}

QString pairPath()
{
    const auto config = QStandardPaths::writableLocation(QStandardPaths::ConfigLocation);
    return config.isEmpty() ? QString() : config + "/protondrivesync/pair.json";
}

QString enginePath()
{
    return qEnvironmentVariable("PROTONDRIVESYNC_ENGINE", "/usr/share/protondrivesync/proton_folder_sync.py");
}

QProcessEnvironment hostEnvironment()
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

bool openExternalUrl(const QUrl &url)
{
    if (!qEnvironmentVariableIsSet("PROTONDRIVESYNC_APPIMAGE_ENV"))
        return QDesktopServices::openUrl(url);
    QProcess proc;
    proc.setProcessEnvironment(hostEnvironment());
    proc.setProgram(QStringLiteral("xdg-open"));
    proc.setArguments({url.toString()});
    return proc.startDetached();
}

QString escapeSystemdExecArg(QString value)
{
    value.replace('\\', QStringLiteral("\\\\"));
    value.replace('"', QStringLiteral("\\\""));
    value.replace('%', QStringLiteral("%%"));
    return QStringLiteral("\"%1\"").arg(value);
}

struct Output {
    QByteArray bytes;
    bool truncated = false;
    qsizetype limit = logLimit;

    void append(const QByteArray &data)
    {
        bytes += data;
        if (limit > 0 && bytes.size() > limit) {
            bytes.remove(0, bytes.size() - limit);
            truncated = true;
        }
    }
};

struct CommandResult {
    Output out;
    Output err;
    QString error;
    int exitCode = -1;

    bool ok() const { return error.isEmpty() && exitCode == 0; }

    QString details() const
    {
        return error.isEmpty() ? Backend::tr("Exit code %1").arg(exitCode) : error;
    }

    QString text() const
    {
        QString text = QString::fromUtf8(out.bytes).trimmed();
        const auto stderrText = QString::fromUtf8(err.bytes).trimmed();
        if (!stderrText.isEmpty()) {
            if (!text.isEmpty())
                text += '\n';
            text += stderrText;
        }
        if (out.truncated || err.truncated)
            text.prepend(Backend::tr("[Earlier output omitted]") + '\n');
        return text;
    }

    QString diagnostic() const
    {
        const auto output = text().simplified();
        if (output.isEmpty())
            return details();
        constexpr qsizetype limit = 500;
        return output.size() <= limit ? output : Backend::tr("%1…").arg(output.left(limit));
    }
};

QProcess *runCommand(QObject *owner, const QString &program, const QStringList &arguments,
                     std::function<void(const CommandResult &)> done, bool discardOutput = false)
{
    auto *process = new QProcess(owner);
    process->setProcessEnvironment(hostEnvironment());
    auto result = std::make_shared<CommandResult>();
    // Preview contains a complete plan, so do not discard rows from it.
    if (program == QStringLiteral("/usr/bin/python3") && arguments.contains(QStringLiteral("preview")))
        result->out.limit = 0;
    process->setStandardInputFile(QProcess::nullDevice());
    if (discardOutput) {
        process->setStandardOutputFile(QProcess::nullDevice());
        process->setStandardErrorFile(QProcess::nullDevice());
    }

    const auto readOutput = [process, result, discardOutput] {
        if (discardOutput)
            return;
        result->out.append(process->readAllStandardOutput());
        result->err.append(process->readAllStandardError());
    };
    if (!discardOutput) {
        QObject::connect(process, &QProcess::readyReadStandardOutput, process, readOutput);
        QObject::connect(process, &QProcess::readyReadStandardError, process, readOutput);
    }
    const auto complete = [process, result, done = std::move(done), readOutput] {
        readOutput();
        process->deleteLater();
        done(*result);
    };
    QObject::connect(process, &QProcess::errorOccurred, owner,
                     [process, result, complete](QProcess::ProcessError error) {
        if (result->error.isEmpty())
            result->error = process->errorString();
        if (error == QProcess::FailedToStart)
            complete();
    });
    QObject::connect(process, &QProcess::finished, owner,
                     [process, result, complete](int code, QProcess::ExitStatus status) {
        result->exitCode = code;
        if (status != QProcess::NormalExit && result->error.isEmpty())
            result->error = process->errorString();
        complete();
    });
    if (program != QStringLiteral("/usr/bin/python3")) {
        QTimer::singleShot(60000, process, [process, result] {
            if (process->state() != QProcess::NotRunning) {
                result->error = Backend::tr("The command timed out.");
                process->kill();
            }
        });
    }
    process->start(program, arguments);
    return process;
}

QString extractJournalCursor(QByteArray &bytes)
{
    static constexpr QByteArrayView prefix("-- cursor: ");
    qsizetype end = bytes.size();
    while (end > 0 && (bytes.at(end - 1) == '\n' || bytes.at(end - 1) == '\r'
                       || bytes.at(end - 1) == ' ' || bytes.at(end - 1) == '\t')) {
        --end;
    }
    if (end == 0) {
        bytes.clear();
        return {};
    }
    const qsizetype lastNewline = bytes.lastIndexOf('\n', end - 1);
    const qsizetype lineStart = lastNewline >= 0 ? lastNewline + 1 : 0;
    const QByteArrayView lastLine(bytes.constData() + lineStart, end - lineStart);
    if (!lastLine.startsWith(prefix))
        return {};
    const auto cursor = QString::fromUtf8(lastLine.sliced(prefix.size()).trimmed());
    bytes.truncate(lastNewline >= 0 ? lastNewline : 0);
    return cursor;
}

void appendDetailTail(QByteArray &buf, QByteArrayView line)
{
    if (!buf.isEmpty())
        buf.append('\n');
    buf.append(line);
    if (buf.size() > detailByteLimit * 2) {
        const qsizetype cut = buf.indexOf('\n', buf.size() - detailByteLimit);
        if (cut >= 0)
            buf.remove(0, cut + 1);
        else
            buf.remove(0, buf.size() - detailByteLimit);
    }
}
}

ActivityModel::ActivityModel(QObject *parent)
    : QAbstractListModel(parent)
{
}

int ActivityModel::rowCount(const QModelIndex &parent) const
{
    return parent.isValid() ? 0 : static_cast<int>(m_rows.size());
}

QVariant ActivityModel::data(const QModelIndex &index, int role) const
{
    if (!index.isValid() || index.row() < 0 || index.row() >= m_rows.size())
        return {};
    const auto &item = m_rows.at(index.row());
    switch (role) {
    case PathRole: return item.path;
    case ActionRole: return item.action;
    case LabelRole: return item.label;
    case TimeRole: return item.time;
    case UidRole: return item.uid;
    case FolderRole: return item.folder;
    default: return {};
    }
}

QHash<int, QByteArray> ActivityModel::roleNames() const
{
    return {
        {PathRole, QByteArrayLiteral("itemPath")},
        {ActionRole, QByteArrayLiteral("itemAction")},
        {LabelRole, QByteArrayLiteral("itemLabel")},
        {TimeRole, QByteArrayLiteral("itemTime")},
        {UidRole, QByteArrayLiteral("itemUid")},
        {FolderRole, QByteArrayLiteral("itemFolder")},
    };
}

void ActivityModel::setRows(QList<ActivityItem> rows)
{
    if (rows == m_rows)
        return;
    if (!m_rows.isEmpty() && !rows.isEmpty()) {
        qsizetype added = -1;
        if (rows.size() > m_rows.size()) {
            added = rows.size() - m_rows.size();
        } else if (rows.size() == m_rows.size()) {
            const auto idx = rows.indexOf(m_rows.constFirst());
            if (idx > 0)
                added = idx;
        }
        if (added > 0 && added < rows.size()) {
            const qsizetype kept = rows.size() - added;
            if (kept <= m_rows.size()) {
                bool match = true;
                for (qsizetype i = 0; i < kept; ++i) {
                    if (rows.at(added + i) != m_rows.at(i)) {
                        match = false;
                        break;
                    }
                }
                if (match) {
                    if (kept < m_rows.size()) {
                        beginRemoveRows(QModelIndex(), static_cast<int>(kept), static_cast<int>(m_rows.size() - 1));
                        m_rows.resize(kept);
                        endRemoveRows();
                    }
                    beginInsertRows(QModelIndex(), 0, static_cast<int>(added - 1));
                    m_rows = std::move(rows);
                    endInsertRows();
                    return;
                }
            }
        }
    }
    beginResetModel();
    m_rows = std::move(rows);
    endResetModel();
}

Backend::Backend(bool startHidden, QObject *parent)
    : QObject(parent), m_ignorePatterns(defaultIgnorePatterns().join('\n')),
      m_status(tr("Choose a folder and preview the sync.")),
      m_windowVisible(!startHidden)
{
    loadPair();
    auto *portalWatcher = new QDBusServiceWatcher(portal, QDBusConnection::sessionBus(),
                                                  QDBusServiceWatcher::WatchForUnregistration, this);
    connect(portalWatcher, &QDBusServiceWatcher::serviceUnregistered, this, [this] {
        if (!m_requestPath.isEmpty()) {
            disconnectFolderRequest();
            finish(tr("The folder picker became unavailable."));
        }
    });
    m_refreshTimer.setInterval(2000);
    connect(&m_refreshTimer, &QTimer::timeout, this, [this] { refresh(false); });
    refresh(true);
    checkConnection();
}

QString Backend::folderName() const
{
    if (m_folder.isEmpty())
        return {};
    const auto name = QFileInfo(m_folder).fileName();
    return name.isEmpty() ? m_folder : name;
}

QString Backend::remote() const
{
    return m_remote.startsWith(drivePrefix) ? m_remote.mid(drivePrefix.size()) : m_remote;
}

bool Backend::matchesSavedPair() const
{
    return m_hasSavedPair && m_folder == m_savedFolder && m_remote == m_savedRemote
        && m_propagateDeletions == m_savedPropagateDeletions
        && m_ignorePatterns == m_savedIgnorePatterns;
}

void Backend::recordSavedPair()
{
    m_savedFolder = m_folder;
    m_savedRemote = m_remote;
    m_savedPropagateDeletions = m_propagateDeletions;
    m_savedIgnorePatterns = m_ignorePatterns;
    m_hasSavedPair = true;
}

bool Backend::canStart() const
{
    return m_approved || matchesSavedPair();
}

void Backend::setWindowVisible(bool visible)
{
    if (m_windowVisible == visible)
        return;
    m_windowVisible = visible;
    updateRefreshInterval();
    if (visible) {
        if (!m_busy && !m_refreshing
            && (m_active || (!m_loadedFullHistory && m_readHistory && !m_showingPreview))) {
            refresh(false);
        }
    } else {
        trimProcessMemory();
    }
}

void Backend::setRemote(const QString &remote)
{
    const auto fullPath = remote.isEmpty() ? QString() : drivePrefix + remote;
    if (m_busy || m_active || m_remote == fullPath)
        return;
    m_remote = fullPath;
    m_readHistory = m_showingPreview = false;
    resetJournalState();
    setActivity({});
    m_approved = false;
    m_status = matchesSavedPair() ? tr("Sync is paused.") : tr("Preview the sync before starting.");
    emit changed();
}

void Backend::chooseFolder()
{
    if (m_busy || m_active)
        return;

    auto bus = QDBusConnection::sessionBus();
    if (!bus.isConnected()) {
        finish(tr("Cannot open the folder picker: the session bus is unavailable."));
        return;
    }

    auto sender = bus.baseService().mid(1);
    sender.replace('.', '_');
    auto token = QStringLiteral("protondrivesync_") + QUuid::createUuid().toString(QUuid::Id128);
    m_requestPath = QStringLiteral("%1/request/%2/%3").arg(portalPath, sender, token);
    if (!bus.connect(portal, m_requestPath, requestInterface, "Response", this,
                     SLOT(folderResponse(uint,QVariantMap)))) {
        m_requestPath.clear();
        finish(tr("Cannot listen for a response from the folder picker."));
        return;
    }

    const QVariantMap options{{"directory", true}, {"handle_token", token}};
    auto call = QDBusMessage::createMethodCall(portal, portalPath,
                                               "org.freedesktop.portal.FileChooser", "OpenFile");
    call << QStringLiteral("") << tr("Choose a sync folder") << options;
    auto *watcher = new QDBusPendingCallWatcher(bus.asyncCall(call), this);
    connect(watcher, &QDBusPendingCallWatcher::finished, this,
            [this, path = m_requestPath](QDBusPendingCallWatcher *watcher) {
        const QDBusPendingReply<QDBusObjectPath> reply = *watcher;
        watcher->deleteLater();
        if (m_requestPath != path)
            return;
        if (reply.isError()) {
            disconnectFolderRequest();
            finish(tr("Cannot open the folder picker: %1").arg(reply.error().message()));
        } else if (reply.value().path() != path) {
            disconnectFolderRequest();
            m_requestPath = reply.value().path();
            if (!QDBusConnection::sessionBus().connect(portal, m_requestPath, requestInterface,
                                                       "Response", this,
                                                       SLOT(folderResponse(uint,QVariantMap)))) {
                m_requestPath.clear();
                finish(tr("Cannot listen for a response from the folder picker."));
            }
        }
    });
    m_busy = true;
    emit changed();
}

void Backend::disconnectFolderRequest()
{
    QDBusConnection::sessionBus().disconnect(portal, m_requestPath, requestInterface, "Response",
                                             this, SLOT(folderResponse(uint,QVariantMap)));
    m_requestPath.clear();
}

void Backend::folderResponse(uint response, const QVariantMap &results)
{
    if (m_requestPath.isEmpty())
        return;
    disconnectFolderRequest();
    if (response == 1) {
        finish(m_status);
        return;
    }
    if (response != 0) {
        finish(tr("The folder picker failed."));
        return;
    }

    const auto uri = QUrl(results.value("uris").toStringList().value(0));
    const auto folder = uri.toLocalFile();
    if (!uri.isLocalFile() || !QDir::isAbsolutePath(folder) || !QFileInfo(folder).isDir()) {
        finish(tr("The folder picker did not return a valid local folder."));
        return;
    }
    if (m_folder == folder) {
        finish(m_status);
        return;
    }
    const auto previousDefault = drivePrefix + QFileInfo(m_folder).fileName();
    if (remote().isEmpty() || m_remote == previousDefault)
        m_remote = drivePrefix + QFileInfo(folder).fileName();
    m_folder = folder;
    m_readHistory = m_showingPreview = false;
    resetJournalState();
    setActivity({});
    m_approved = false;
    finish(matchesSavedPair() ? tr("Sync is paused.") : tr("Preview the sync before starting."));
}

void Backend::login()
{
    if (m_busy || m_active || m_checkingConnection)
        return;
    m_busy = true;
    m_approved = false;
    m_loginCancelled = false;
    m_status = tr("Signing in through your browser…");
    m_connectionStatus = tr("Waiting for browser sign-in…");
    m_connected = false;
    m_loginProcess = runCommand(this, "/usr/bin/python3", {enginePath(), "login"},
                                [this](const CommandResult &result) {
        const bool cancelled = m_loginCancelled;
        m_loginCancelled = false;
        m_loginProcess = nullptr;
        if (cancelled) {
            m_connectionStatus = tr("Sign-in cancelled.");
            finish(tr("Sign-in cancelled."));
        } else {
            finish(result.ok() ? tr("Sign-in complete. Preview the sync before starting.")
                               : tr("Sign-in failed: %1").arg(result.details()));
        }
        checkConnection();
    }, true); // Authentication output can contain a sign-in URL, even on failure.
    emit changed();
}

void Backend::cancelLogin()
{
    if (!m_loginProcess)
        return;
    m_loginCancelled = true;
    m_status = tr("Cancelling sign-in…");
    m_connectionStatus = tr("Cancelling sign-in…");
    emit changed();
    QPointer<QProcess> proc = m_loginProcess;
    proc->terminate();
    QTimer::singleShot(2000, this, [proc] {
        if (proc && proc->state() != QProcess::NotRunning)
            proc->kill();
    });
}

void Backend::checkConnection()
{
    if (m_checkingConnection)
        return;
    m_checkingConnection = true;
    m_connectionStatus = tr("Checking Proton Drive sign-in…");
    emit changed();
    runCommand(this, "/usr/bin/python3", {enginePath(), "auth-check"},
               [this](const CommandResult &result) {
        m_checkingConnection = false;
        if (result.error.isEmpty() && result.exitCode == 75) {
            if (m_active && (m_syncState == "current" || m_syncState == "syncing" || m_syncState == "held"))
                m_connected = true;
            m_connectionStatus = m_connected
                ? tr("Signed in to Proton Drive")
                : tr("Another Proton Drive operation is running. Check again shortly.");
        } else {
            m_connected = result.ok();
            m_connectionStatus = m_connected ? tr("Signed in to Proton Drive")
                                             : tr("Could not verify sign-in. Sign in or check again.");
        }
        emit changed();
    }, true);
}

void Backend::setPropagateDeletions(bool enabled)
{
    if (m_busy || m_active || m_propagateDeletions == enabled)
        return;
    m_propagateDeletions = enabled;
    m_approved = false;
    m_status = matchesSavedPair() ? tr("Sync is paused.") : tr("Preview the sync before starting.");
    emit changed();
}

void Backend::setIgnorePatterns(const QString &patterns)
{
    QString normalized = patterns;
    normalized.replace(QStringLiteral("\r\n"), QStringLiteral("\n"));
    normalized.replace('\r', '\n');
    if (m_busy || m_active || m_ignorePatterns == normalized)
        return;
    m_ignorePatterns = normalized;
    m_approved = false;
    m_showingPreview = false;
    resetJournalState();
    setActivity({});
    m_status = matchesSavedPair() ? tr("Sync is paused.") : tr("Preview the sync before starting.");
    emit changed();
}

void Backend::resetIgnorePatterns()
{
    setIgnorePatterns(defaultIgnorePatterns().join('\n'));
}

bool Backend::preview()
{
    if (m_busy || m_active)
        return false;
    m_approved = false;
    if (const auto error = patternError(m_ignorePatterns); !error.isEmpty()) {
        finish(error);
        return false;
    }
    if (m_folder.isEmpty() || remote().trimmed().isEmpty()) {
        finish(tr("Choose a local folder and enter a remote folder before previewing."));
        return false;
    }
    auto cleanRemote = remote().trimmed();
    if (cleanRemote.startsWith(drivePrefix))
        cleanRemote.remove(0, drivePrefix.size());
    while (cleanRemote.startsWith('/'))
        cleanRemote.remove(0, 1);
    while (cleanRemote.endsWith('/'))
        cleanRemote.chop(1);
    const auto parts = cleanRemote.split('/');
    if (cleanRemote.isEmpty() || std::any_of(parts.cbegin(), parts.cend(), [](const QString &part) {
            return part.isEmpty() || part == "." || part == ".." || part != part.trimmed();
        })) {
        finish(tr("Enter a valid Drive folder path under My files, such as Projects or Work/Projects."));
        return false;
    }
    if (m_remote != drivePrefix + cleanRemote) {
        m_remote = drivePrefix + cleanRemote;
        emit changed();
    }
    m_busy = true;
    m_status = tr("Previewing sync…");
    m_showingPreview = true;
    resetJournalState();
    setActivity({});
    emit changed();
    QStringList args{enginePath(), "preview", m_folder, "--remote", m_remote,
                     "--replace-default-ignores", "--resolve-conflicts"};
    if (m_propagateDeletions) args.append("--propagate-deletions");
    if (!m_ignorePatterns.isEmpty()) {
        for (const auto &pattern : m_ignorePatterns.split('\n'))
            args.append("--ignore-pattern=" + pattern);
    }
    runCommand(this, "/usr/bin/python3", args,
               [this](const CommandResult &result) {
        applyActivityBytes(result.out.bytes, result.err.bytes,
                           result.out.truncated || result.err.truncated, false);
        m_approved = result.ok();
        finish(result.ok() ? tr("Preview complete. You can now start sync.")
                           : tr("Preview failed: %1").arg(result.diagnostic()));
        trimProcessMemory();
    });
    return true;
}

void Backend::loadPair()
{
    const auto path = pairPath();
    if (path.isEmpty()) {
        m_status = tr("Cannot locate the configuration directory.");
        return;
    }
    QFile file(path);
    if (!file.exists())
        return;
    if (!file.open(QIODevice::ReadOnly)) {
        m_status = tr("Cannot read the saved folder pair: %1").arg(file.errorString());
        return;
    }
    const auto pair = QJsonDocument::fromJson(file.readAll()).object();
    if (pair.value("folder").toString().isEmpty() || pair.value("remote").toString().isEmpty()) {
        m_status = tr("The saved folder pair is invalid.");
        return;
    }
    const auto patternsValue = pair.value("ignorePatterns");
    QStringList patterns;
    if (!patternsValue.isUndefined()) {
        if (!patternsValue.isArray() || patternsValue.toArray().size() > 100) {
            m_status = tr("The saved ignore patterns are invalid.");
            return;
        }
        for (const auto &value : patternsValue.toArray()) {
            if (!value.isString() || value.toString().isEmpty() || value.toString().contains('\n')) {
                m_status = tr("The saved ignore patterns are invalid.");
                return;
            }
            patterns.append(value.toString());
        }
        if (!patternError(patterns.join('\n')).isEmpty()) {
            m_status = tr("The saved ignore patterns are invalid.");
            return;
        }
    }
    if (!pair.value("replaceDefaultIgnores").toBool()) {
        QStringList merged = defaultIgnorePatterns();
        for (const auto &pattern : patterns) {
            if (!merged.contains(pattern))
                merged.append(pattern);
        }
        patterns = std::move(merged);
    }
    m_ignorePatterns = patterns.join('\n');
    m_folder = pair.value("folder").toString();
    m_remote = pair.value("remote").toString();
    m_propagateDeletions = pair.contains("propagateDeletions") ? pair.value("propagateDeletions").toBool() : true;
    m_readHistory = true;
    if (pair.value("replaceDefaultIgnores").toBool() && pair.value("resolveConflicts").toBool()) {
        recordSavedPair();
        m_status = tr("Sync is paused.");
    } else {
        m_hasSavedPair = false;
        m_status = tr("Preview the sync before starting.");
    }
}

QString Backend::savePair() const
{
    const auto path = pairPath();
    if (path.isEmpty())
        return tr("Cannot locate the configuration directory.");
    const auto directory = QFileInfo(path).absolutePath();
    if (!QDir().mkpath(directory))
        return tr("Cannot create the configuration directory: %1").arg(directory);

    QSaveFile file(path);
    file.setDirectWriteFallback(false);
    const auto patterns = m_ignorePatterns.isEmpty() ? QStringList{} : m_ignorePatterns.split('\n');
    const auto data = QJsonDocument(QJsonObject{{"folder", m_folder}, {"remote", m_remote},
                                               {"propagateDeletions", m_propagateDeletions},
                                               {"replaceDefaultIgnores", true},
                                               {"resolveConflicts", true},
                                               {"ignorePatterns", QJsonArray::fromStringList(patterns)}})
                          .toJson(QJsonDocument::Compact);
    if (!file.open(QIODevice::WriteOnly)
        || !file.setPermissions(QFileDevice::ReadOwner | QFileDevice::WriteOwner)
        || file.write(data) != data.size() || !file.commit()) {
        return tr("Cannot save the folder pair: %1").arg(file.errorString());
    }
    return {};
}

QString Backend::ensureAppImageService(bool *installed) const
{
    if (installed)
        *installed = false;
    const auto appImage = qEnvironmentVariable("APPIMAGE");
    const auto config = QStandardPaths::writableLocation(QStandardPaths::ConfigLocation);
    const auto userUnit = config.isEmpty() ? QString() : config + "/systemd/user/" + service;
    if (appImage.isEmpty()) {
        if (qEnvironmentVariableIsSet("PROTONDRIVESYNC_APPIMAGE_ENV")
            && !QFileInfo::exists(QStringLiteral("/usr/lib/systemd/user/") + service)
            && (userUnit.isEmpty() || !QFileInfo::exists(userUnit))) {
            return tr("Run the AppImage directly so the background sync service can be registered.");
        }
        return {};
    }
    if (!QFileInfo(appImage).isFile())
        return tr("Cannot register the background sync service: AppImage path is unavailable.");
    if (userUnit.isEmpty())
        return tr("Cannot locate the systemd user configuration directory.");
    const auto directory = QFileInfo(userUnit).absolutePath();
    if (!QDir().mkpath(directory))
        return tr("Cannot create the systemd user unit directory: %1").arg(directory);

    const auto unitContent = QStringLiteral(
        "[Unit]\n"
        "Description=ProtonDriveSync two-way folder sync\n"
        "After=graphical-session.target\n"
        "\n"
        "[Service]\n"
        "Type=exec\n"
        "Environment=PATH=/usr/local/bin:/usr/bin:/bin\n"
        "ExecStart=%1 --engine watch --pair-file %E/protondrivesync/pair.json\n"
        "Restart=on-failure\n"
        "RestartSec=30s\n"
        "UMask=0077\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n").arg(escapeSystemdExecArg(appImage)).toUtf8();

    QSaveFile file(userUnit);
    file.setDirectWriteFallback(false);
    if (!file.open(QIODevice::WriteOnly)
        || !file.setPermissions(QFileDevice::ReadOwner | QFileDevice::WriteOwner)
        || file.write(unitContent) != unitContent.size() || !file.commit()) {
        return tr("Cannot write the background sync service file: %1").arg(file.errorString());
    }
    if (installed)
        *installed = true;
    return {};
}

void Backend::start()
{
    if (m_busy || m_active)
        return;
    if (!canStart()) {
        finish(tr("Preview the current folder pair before starting sync."));
        return;
    }
    if (const auto error = patternError(m_ignorePatterns); !error.isEmpty()) {
        finish(error);
        return;
    }
    if (m_folder.isEmpty() || !QFileInfo(m_folder).isDir() || remote().trimmed().isEmpty()) {
        finish(tr("Choose an existing local folder and a Drive folder before starting sync."));
        return;
    }
    m_busy = true;
    m_status = tr("Starting sync…");
    emit changed();
    // Recheck immediately before writing; the service can be started outside this app.
    checkService([this](const QString &error) {
        if (!error.isEmpty()) {
            finish(error);
        } else if (m_active) {
            finish(tr("Sync is already active. Stop it before changing the folder pair."));
        } else {
            const auto path = pairPath();
            if (!matchesSavedPair() || path.isEmpty() || !QFileInfo::exists(path)) {
                if (const auto saveError = savePair(); !saveError.isEmpty()) {
                    finish(saveError);
                    return;
                }
                recordSavedPair();
            }
            bool installedUnit = false;
            if (const auto unitError = ensureAppImageService(&installedUnit); !unitError.isEmpty()) {
                finish(unitError);
                return;
            }
            m_readHistory = true;
            if (installedUnit) {
                runCommand(this, "systemctl", {"--user", "daemon-reload"},
                           [this](const CommandResult &reloadResult) {
                    if (!reloadResult.ok()) {
                        finish(tr("Cannot reload systemd user services: %1").arg(reloadResult.diagnostic()));
                        return;
                    }
                    changeService(true);
                });
            } else {
                changeService(true);
            }
        }
    });
}

void Backend::stop()
{
    if (m_busy || !m_active)
        return;
    m_busy = true;
    m_status = tr("Stopping sync…");
    emit changed();
    changeService(false);
}

void Backend::changeService(bool enable)
{
    runCommand(this, "systemctl", {"--user", enable ? "enable" : "disable", "--now", service},
               [this, enable](const CommandResult &result) {
        const auto commandError = result.ok() ? QString() : (enable
            ? tr("Cannot start sync: %1") : tr("Cannot stop sync: %1")).arg(result.diagnostic());
        checkService([this, enable, commandError](const QString &error) {
            if (!commandError.isEmpty()) {
                finish(error.isEmpty() ? commandError : tr("%1 %2").arg(commandError, error));
            } else if (!error.isEmpty()) {
                finish(error);
            } else if (enable ? m_serviceState != "active" : m_active) {
                finish(enable ? tr("The sync service did not become active.")
                              : tr("The sync service is still active."));
            } else if (m_active) {
                m_status = tr("Sync is active.");
                readJournal(false, true);
            } else {
                finish(tr("Sync is stopped."));
            }
        });
    });
}

void Backend::checkService(std::function<void(const QString &error)> done)
{
    runCommand(this, "systemctl",
               {"--user", "show", "--property=ActiveState", "--property=SubState",
                "--property=InvocationID", service},
               [this, done = std::move(done)](const CommandResult &result) {
        if (!result.ok()) {
            done(tr("Cannot check the sync service: %1").arg(result.diagnostic()));
            return;
        }
        QByteArray state;
        QByteArray subState;
        QByteArray invocationId;
        for (const auto &rawLine : result.out.bytes.split('\n')) {
            const auto line = rawLine.trimmed();
            if (line.startsWith("ActiveState="))
                state = line.mid(12);
            else if (line.startsWith("SubState="))
                subState = line.mid(9);
            else if (line.startsWith("InvocationID="))
                invocationId = line.mid(13);
        }
        const bool stopped = state == "inactive" || state == "failed";
        const bool running = state == "active" || state == "activating" || state == "reloading"
                          || state == "deactivating" || state == "refreshing" || state == "maintenance";
        if (!running && !stopped) {
            done(tr("Cannot determine whether the sync service is active."));
            return;
        }
        const bool prevActive = m_active;
        const auto prevSyncState = m_syncState;
        const auto prevInvocationId = m_invocationId;
        const int prevDone = m_progressDone;
        const int prevTotal = m_progressTotal;
        m_serviceState = state;
        m_serviceSubState = subState;
        m_invocationId = QString::fromUtf8(invocationId);
        const bool invocationChanged = m_invocationId != prevInvocationId;
        if (invocationChanged) {
            m_hasMatchedStatus = false;
            if (!prevInvocationId.isEmpty())
                m_journalCursor.clear();
        }
        if (!running) {
            m_syncState = (state == "failed") ? QStringLiteral("error") : QStringLiteral("stopped");
            m_progressDone = 0;
            m_progressTotal = 0;
        } else if (state == "activating" && (subState == "auto-restart" || subState == "auto-restart-queued")) {
            m_syncState = QStringLiteral("retrying");
            m_progressDone = 0;
            m_progressTotal = 0;
        } else if (state != "active") {
            m_syncState = QStringLiteral("checking");
            m_progressDone = 0;
            m_progressTotal = 0;
        } else if (m_syncState == "stopped" || m_syncState == "error"
                   || (invocationChanged && !m_invocationId.isEmpty())) {
            m_syncState = QStringLiteral("checking");
            m_progressDone = 0;
            m_progressTotal = 0;
        }
        if (m_active != running) {
            m_active = running;
            if (m_active)
                m_approved = m_showingPreview = false;
        }
        updateRefreshInterval();
        if (m_active != prevActive || m_syncState != prevSyncState
            || m_progressDone != prevDone || m_progressTotal != prevTotal) {
            emit changed();
        }
        done({});
    });
}

void Backend::refresh()
{
    refresh(true);
}

void Backend::refresh(bool userInitiated)
{
    if (m_busy || m_refreshing)
        return;
    const bool wasActive = m_active;
    const bool background = !userInitiated;
    if (background) {
        m_refreshing = true;
    } else {
        m_busy = true;
        emit changed();
    }
    checkService([this, wasActive, background](const QString &error) {
        if (background && m_busy) {
            m_refreshing = false;
            return;
        }
        auto complete = [this, background](const QString &status) {
            if (background) {
                m_refreshing = false;
                if (!m_busy && m_status != status) {
                    m_status = status;
                    emit changed();
                }
            } else {
                finish(status);
            }
        };
        if (!error.isEmpty()) {
            complete(error);
        } else if (!m_active) {
            QString nextStatus = m_status;
            if (m_serviceState == "failed")
                nextStatus = tr("The sync service failed.");
            else if (wasActive)
                nextStatus = tr("Sync is stopped.");
            if (m_readHistory && !m_showingPreview) {
                if (m_status != nextStatus) {
                    m_status = nextStatus;
                    if (background)
                        emit changed();
                }
                readJournal(background, !background || (m_windowVisible && !m_loadedFullHistory));
            } else {
                complete(nextStatus);
            }
        } else {
            if (!background || m_serviceState != "active") {
                QString nextStatus;
                if (m_serviceState == "active")
                    nextStatus = tr("Sync is active.");
                else if (m_serviceSubState == "auto-restart" || m_serviceSubState == "auto-restart-queued")
                    nextStatus = tr("Sync service failed and will retry. See Details.");
                else
                    nextStatus = tr("The sync service is in transition.");
                if (m_status != nextStatus) {
                    m_status = nextStatus;
                    if (background)
                        emit changed();
                }
            }
            readJournal(background, !background || (m_windowVisible && !m_loadedFullHistory));
        }
    });
}

void Backend::readJournal(bool background, bool forceFull)
{
    const bool incremental = background && !forceFull && !m_showingPreview && !m_journalCursor.isEmpty();
    const bool fullWindowRead = !incremental && (m_windowVisible || m_loadedFullHistory);
    QStringList args{QStringLiteral("--user"), QStringLiteral("-u"), service};
    if (incremental) {
        args << (QStringLiteral("--after-cursor=") + m_journalCursor);
    } else {
        args << QStringLiteral("-n") << (fullWindowRead ? QStringLiteral("10000") : QStringLiteral("1000"));
    }
    args << QStringLiteral("--no-pager") << QStringLiteral("-o") << QStringLiteral("cat")
         << QStringLiteral("--show-cursor");

    runCommand(this, "journalctl", args,
               [this, background, incremental, fullWindowRead](const CommandResult &result) {
        if (background && m_busy) {
            m_refreshing = false;
            return;
        }
        if (!result.ok()) {
            if (incremental) {
                // Cursor may be invalid after journal rotation; retry with a bounded full read.
                m_journalCursor.clear();
                readJournal(background, true);
                return;
            }
            if (background)
                m_refreshing = false;
            const auto err = tr("Cannot read the sync log: %1").arg(result.diagnostic());
            if (background) {
                if (m_status != err) {
                    m_status = err;
                    emit changed();
                }
            } else {
                finish(err);
            }
            return;
        }
        if (background)
            m_refreshing = false;
        if (fullWindowRead)
            m_loadedFullHistory = true;

        QByteArray outBytes = result.out.bytes;
        const auto cursor = extractJournalCursor(outBytes);
        if (!cursor.isEmpty())
            m_journalCursor = cursor;
        const bool hasText = !outBytes.trimmed().isEmpty() || !result.err.bytes.trimmed().isEmpty();

        const auto prevStatus = m_status;
        const auto prevSyncState = m_syncState;
        const int prevDone = m_progressDone;
        const int prevTotal = m_progressTotal;
        const bool prevConnected = m_connected;
        const auto prevConnStatus = m_connectionStatus;
        const auto prevLog = m_log;

        if (!incremental || hasText
            || (m_serviceState == "active" && !m_hasMatchedStatus && !m_hasFallbackStatus)) {
            applyActivityBytes(outBytes, result.err.bytes,
                               result.out.truncated || result.err.truncated, incremental);
        }
        outBytes.clear();
        updateRefreshInterval();

        const bool anyChanged = m_status != prevStatus || m_syncState != prevSyncState
            || m_progressDone != prevDone || m_progressTotal != prevTotal
            || m_connected != prevConnected || m_connectionStatus != prevConnStatus
            || m_log != prevLog;
        if (background) {
            if (anyChanged)
                emit changed();
        } else {
            finish(m_status);
        }
        if (!incremental)
            trimProcessMemory();
    });
}

void Backend::resetJournalState()
{
    m_journalCursor.clear();
    m_lastMatchedStatus = {};
    m_lastFallbackStatus = {};
    m_hasMatchedStatus = false;
    m_hasFallbackStatus = false;
    m_sawAnyInvocation = false;
    m_loadedFullHistory = false;
}

void Backend::applyActivityBytes(const QByteArray &outBytes, const QByteArray &errBytes,
                                 bool truncated, bool incremental)
{
    if (!incremental) {
        m_lastMatchedStatus = {};
        m_lastFallbackStatus = {};
        m_hasMatchedStatus = false;
        m_hasFallbackStatus = false;
        m_sawAnyInvocation = false;
    }

    QByteArray detailBytes;
    if (truncated)
        detailBytes = tr("[Earlier output omitted]").toUtf8();

    QList<ActivityItem> incoming;
    static constexpr QByteArrayView prefix(activityPrefix, sizeof(activityPrefix) - 1);
    const QLocale locale;

    auto processChunk = [&](const QByteArray &chunk) {
        qsizetype pos = 0;
        const qsizetype size = chunk.size();
        while (pos < size) {
            qsizetype nl = chunk.indexOf('\n', pos);
            const qsizetype end = nl >= 0 ? nl : size;
            qsizetype lineEnd = end;
            if (lineEnd > pos && chunk.at(lineEnd - 1) == '\r')
                --lineEnd;
            const QByteArrayView line(chunk.constData() + pos, lineEnd - pos);
            pos = nl >= 0 ? nl + 1 : size;

            if (!line.startsWith(prefix)) {
                appendDetailTail(detailBytes, line);
                continue;
            }
            const auto payload = line.sliced(prefix.size());
            const auto event = QJsonDocument::fromJson(
                QByteArray::fromRawData(payload.data(), payload.size())).object();
            if (event.value("remote").toString() != m_remote)
                continue;
            if (event.contains("status")) {
                if (m_serviceState != "active")
                    continue;
                const auto eventInvocation = event.value("invocation").toString();
                if (!eventInvocation.isEmpty())
                    m_sawAnyInvocation = true;
                if (!m_invocationId.isEmpty() && eventInvocation == m_invocationId) {
                    m_lastMatchedStatus = event;
                    m_hasMatchedStatus = true;
                } else if (eventInvocation.isEmpty()) {
                    m_lastFallbackStatus = event;
                    m_hasFallbackStatus = true;
                }
                continue;
            }
            const auto path = event.value("path").toString();
            const auto action = event.value("action").toString();
            const auto label = activityLabel(action);
            if (path.isEmpty() || label.isEmpty())
                continue;
            const auto stamp = QDateTime::fromString(event.value("time").toString(), Qt::ISODate);
            const auto uid = event.value("uid").toString();
            incoming.append(ActivityItem{
                path,
                action,
                label,
                stamp.isValid() ? locale.toString(stamp.toLocalTime(), QLocale::ShortFormat) : QString(),
                validUid(uid) ? uid : QString(),
                event.value("folder").toBool(),
            });
        }
    };

    if (!outBytes.isEmpty())
        processChunk(outBytes);
    if (!errBytes.isEmpty())
        processChunk(errBytes);

    if (m_serviceState == "active" && !m_showingPreview) {
        const bool useMatched = m_hasMatchedStatus;
        const bool useFallback = !useMatched && m_hasFallbackStatus && (m_invocationId.isEmpty() || !m_sawAnyInvocation);
        if (useMatched || useFallback) {
            const auto &statusEvent = useMatched ? m_lastMatchedStatus : m_lastFallbackStatus;
            const auto state = statusEvent.value("status").toString();
            const bool fallback = statusEvent.value("periodicFallback").toBool();
            if (state == "syncing") {
                m_syncState = QStringLiteral("syncing");
                m_progressDone = qMax(0, statusEvent.value("done").toInt());
                m_progressTotal = qMax(0, statusEvent.value("total").toInt());
                if (m_progressTotal > 0) {
                    const int pct = qBound(0, (m_progressDone * 100) / m_progressTotal, 100);
                    m_status = tr("Syncing %1 of %2 files (%3%)").arg(m_progressDone).arg(m_progressTotal).arg(pct);
                } else {
                    m_status = tr("Syncing…");
                }
            } else if (state == "checking") {
                m_syncState = QStringLiteral("checking");
                m_progressDone = 0;
                m_progressTotal = 0;
                m_status = tr("Checking for changes…");
            } else if (state == "retrying") {
                m_syncState = QStringLiteral("retrying");
                m_progressDone = 0;
                m_progressTotal = 0;
                m_status = tr("Sync will retry. See Details.");
            } else if (state == "held") {
                m_syncState = QStringLiteral("held");
                m_progressDone = 0;
                m_progressTotal = 0;
                m_status = tr("Some changes are on hold. See Activity.");
            } else if (state == "current") {
                m_syncState = QStringLiteral("current");
                m_progressDone = 0;
                m_progressTotal = 0;
                m_status = fallback ? tr("Drive events unavailable. Checking periodically.") : tr("Up to date");
            }
            if (!m_connected && !m_checkingConnection
                && (state == "current" || state == "syncing" || state == "held")) {
                m_connected = true;
                m_connectionStatus = tr("Signed in to Proton Drive");
            }
        } else {
            m_syncState = QStringLiteral("checking");
            m_progressDone = 0;
            m_progressTotal = 0;
            m_status = tr("Checking for changes…");
        }
    }

    const auto detailText = QString::fromUtf8(detailBytes).trimmed();
    if (!incremental) {
        m_log = detailText;
    } else if (!detailText.isEmpty()) {
        if (!m_log.isEmpty())
            m_log += '\n';
        m_log += detailText;
    }
    if (m_log.size() > 32 * 1024) {
        m_log = m_log.right(32 * 1024);
        const auto firstNewline = m_log.indexOf('\n');
        if (firstNewline >= 0)
            m_log.remove(0, firstNewline + 1);
        m_log.prepend(m_showingPreview
            ? tr("[Earlier details omitted; preview rows are shown in Activity]\n")
            : tr("[Earlier log lines omitted]\n"));
    }

    if (!incremental || !incoming.isEmpty()) {
        if (m_showingPreview) {
            m_activityModel.setRows(std::move(incoming));
        } else {
            QList<ActivityItem> rows;
            rows.reserve(qMin<qsizetype>(maxActivityRows, incoming.size() + (incremental ? m_activityModel.rows().size() : 0)));
            QSet<QPair<QString, QString>> seen;
            for (auto it = incoming.crbegin(); it != incoming.crend(); ++it) {
                const auto key = qMakePair(it->path, it->action);
                if (seen.contains(key))
                    continue;
                seen.insert(key);
                rows.append(*it);
                if (rows.size() >= maxActivityRows)
                    break;
            }
            if (incremental && rows.size() < maxActivityRows) {
                for (const auto &existing : m_activityModel.rows()) {
                    const auto key = qMakePair(existing.path, existing.action);
                    if (seen.contains(key))
                        continue;
                    seen.insert(key);
                    rows.append(existing);
                    if (rows.size() >= maxActivityRows)
                        break;
                }
            }
            m_activityModel.setRows(std::move(rows));
        }
    }
}

void Backend::setActivity(const QString &output)
{
    applyActivityBytes(output.toUtf8(), {}, false, false);
}

void Backend::updateRefreshInterval()
{
    if (!m_active) {
        if (m_refreshTimer.isActive())
            m_refreshTimer.stop();
        return;
    }
    int interval = 5000;
    if (m_syncState == QStringLiteral("syncing") || m_syncState == QStringLiteral("checking"))
        interval = 2000;
    else if (!m_windowVisible)
        interval = 15000;
    if (m_refreshTimer.interval() != interval)
        m_refreshTimer.setInterval(interval);
    if (!m_refreshTimer.isActive())
        m_refreshTimer.start();
}

void Backend::openDrive(const QString &uid)
{
    if (!validUid(uid))
        return;
    auto url = QUrl(QStringLiteral("https://drive.proton.me"));
    url.setPath('/' + QString(uid).replace('~', '/'));
    if (!openExternalUrl(url)) {
        m_status = tr("Could not open Proton Drive in your browser.");
        emit changed();
    }
}

void Backend::openDriveWeb()
{
    if (!openExternalUrl(QUrl(QStringLiteral("https://drive.proton.me")))) {
        m_status = tr("Could not open Proton Drive in your browser.");
        emit changed();
    }
}

void Backend::openLocalFolder()
{
    if (m_folder.isEmpty() || !QFileInfo(m_folder).isDir())
        return;
    if (!openExternalUrl(QUrl::fromLocalFile(m_folder))) {
        m_status = tr("Could not open the local folder.");
        emit changed();
    }
}

void Backend::openSupport()
{
    if (!openExternalUrl(QUrl(QStringLiteral("https://ko-fi.com/cmoswipe")))) {
        m_status = tr("Could not open the support page in your browser.");
        emit changed();
    }
}

void Backend::finish(const QString &status)
{
    m_status = status;
    m_busy = false;
    emit changed();
}
