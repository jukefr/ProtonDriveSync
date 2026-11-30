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
#include <QRegularExpression>
#include <QSaveFile>
#include <QSet>
#include <QStandardPaths>
#include <QUrl>
#include <QUuid>

#include <algorithm>
#include <memory>
#include <utility>

namespace {
constexpr auto portal = "org.freedesktop.portal.Desktop";
constexpr auto portalPath = "/org/freedesktop/portal/desktop";
constexpr auto requestInterface = "org.freedesktop.portal.Request";
constexpr auto service = "protondrivesync.service";
const auto drivePrefix = QStringLiteral("/my-files/");
constexpr qsizetype logLimit = 4 * 1024 * 1024;
constexpr char activityPrefix[] = "@protondrivesync ";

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

void runCommand(QObject *owner, const QString &program, const QStringList &arguments,
                std::function<void(const CommandResult &)> done, bool discardOutput = false)
{
    auto *process = new QProcess(owner);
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
}
}

Backend::Backend(QObject *parent)
    : QObject(parent), m_ignorePatterns(defaultIgnorePatterns().join('\n')),
      m_status(tr("Choose a folder and preview the sync."))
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

void Backend::setRemote(const QString &remote)
{
    const auto fullPath = remote.isEmpty() || remote.startsWith(drivePrefix) ? remote : drivePrefix + remote;
    if (m_busy || m_active || m_remote == fullPath)
        return;
    m_remote = fullPath;
    m_readHistory = m_showingPreview = false;
    setActivity({});
    m_approved = false;
    m_status = tr("Preview the sync before starting.");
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
    setActivity({});
    m_approved = false;
    finish(tr("Preview the sync before starting."));
}

void Backend::login()
{
    if (m_busy || m_active || m_checkingConnection)
        return;
    m_busy = true;
    m_approved = false;
    m_status = tr("Signing in through your browser…");
    m_connectionStatus = tr("Waiting for browser sign-in…");
    m_connected = false;
    emit changed();
    runCommand(this, "/usr/bin/python3", {enginePath(), "login"},
               [this](const CommandResult &result) {
        finish(result.ok() ? tr("Sign-in complete. Preview the sync before starting.")
                           : tr("Sign-in failed: %1").arg(result.details()));
        checkConnection();
    }, true); // Authentication output can contain a sign-in URL, even on failure.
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
        m_connected = result.ok();
        m_connectionStatus = m_connected ? tr("Signed in to Proton Drive")
                                         : tr("Could not verify sign-in. Sign in or check again.");
        emit changed();
    }, true);
}

void Backend::setPropagateDeletions(bool enabled)
{
    if (m_busy || m_active || m_propagateDeletions == enabled)
        return;
    m_propagateDeletions = enabled;
    m_approved = false;
    m_status = tr("Preview the sync before starting.");
    emit changed();
}

void Backend::setIgnorePatterns(const QString &patterns)
{
    if (m_busy || m_active || m_ignorePatterns == patterns)
        return;
    m_ignorePatterns = patterns;
    m_approved = false;
    m_showingPreview = false;
    setActivity({});
    m_status = tr("Preview the sync before starting.");
    emit changed();
}

void Backend::resetIgnorePatterns()
{
    setIgnorePatterns(defaultIgnorePatterns().join('\n'));
}

void Backend::preview()
{
    if (m_busy || m_active)
        return;
    m_approved = false;
    if (const auto error = patternError(m_ignorePatterns); !error.isEmpty()) {
        finish(error);
        return;
    }
    if (m_folder.isEmpty() || remote().trimmed().isEmpty()) {
        finish(tr("Choose a local folder and enter a remote folder before previewing."));
        return;
    }
    auto cleanRemote = remote().trimmed();
    while (cleanRemote.startsWith('/'))
        cleanRemote.remove(0, 1);
    while (cleanRemote.endsWith('/'))
        cleanRemote.chop(1);
    const auto parts = cleanRemote.split('/');
    if (cleanRemote.isEmpty() || std::any_of(parts.cbegin(), parts.cend(), [](const QString &part) {
            return part.isEmpty() || part == "." || part == ".." || part != part.trimmed();
        })) {
        finish(tr("Enter a valid Drive folder path under My files, such as Projects or Work/Projects."));
        return;
    }
    if (m_remote != drivePrefix + cleanRemote) {
        m_remote = drivePrefix + cleanRemote;
        emit changed();
    }
    m_busy = true;
    m_status = tr("Previewing sync…");
    m_showingPreview = true;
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
        setActivity(result.text());
        m_approved = result.ok();
        finish(result.ok() ? tr("Preview complete. You can now start sync.")
                           : tr("Preview failed: %1").arg(result.diagnostic()));
    });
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
    m_status = tr("Preview the sync before starting.");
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

void Backend::start()
{
    if (m_busy || m_active)
        return;
    if (!m_approved) {
        finish(tr("Preview the current folder pair before starting sync."));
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
        } else if (const auto saveError = savePair(); !saveError.isEmpty()) {
            finish(saveError);
        } else {
            m_readHistory = true;
            changeService(true);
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
                readJournal();
            } else {
                finish(tr("Sync is stopped."));
            }
        });
    });
}

void Backend::checkService(std::function<void(const QString &error)> done)
{
    runCommand(this, "systemctl", {"--user", "show", "--property=ActiveState", "--value", service},
               [this, done = std::move(done)](const CommandResult &result) {
        if (!result.ok()) {
            done(tr("Cannot check the sync service: %1").arg(result.diagnostic()));
            return;
        }
        const auto state = result.out.bytes.trimmed();
        const bool stopped = state == "inactive" || state == "failed";
        const bool running = state == "active" || state == "activating" || state == "reloading"
                          || state == "deactivating" || state == "refreshing" || state == "maintenance";
        if (!running && !stopped) {
            done(tr("Cannot determine whether the sync service is active."));
            return;
        }
        m_serviceState = state;
        if (!running) {
            m_syncState = (state == "failed") ? QStringLiteral("error") : QStringLiteral("stopped");
            m_progressDone = 0;
            m_progressTotal = 0;
        } else if (m_syncState == "stopped" || m_syncState == "error") {
            m_syncState = QStringLiteral("checking");
        }
        if (m_active != running) {
            m_active = running;
            if (m_active) {
                m_approved = m_showingPreview = false;
                m_refreshTimer.start();
            } else {
                m_refreshTimer.stop();
            }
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
                if (!m_busy) {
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
            if (m_serviceState == "failed")
                m_status = tr("The sync service failed.");
            else if (wasActive)
                m_status = tr("Sync is stopped.");
            if (m_readHistory && !m_showingPreview)
                readJournal(background);
            else
                complete(m_status);
        } else {
            m_status = m_serviceState == "active" ? tr("Sync is active.")
                                                    : tr("The sync service is in transition.");
            readJournal(background);
        }
    });
}

void Backend::readJournal(bool background)
{
    runCommand(this, "journalctl", {"--user", "-u", service, "-n", "10000", "--no-pager", "-o", "cat"},
               [this, background](const CommandResult &result) {
        if (background) {
            m_refreshing = false;
            if (m_busy)
                return;
        }
        if (!result.ok()) {
            const auto err = tr("Cannot read the sync log: %1").arg(result.diagnostic());
            if (background) {
                m_status = err;
                emit changed();
            } else {
                finish(err);
            }
            return;
        }
        setActivity(result.text());
        if (background)
            emit changed();
        else
            finish(m_status);
    });
}

void Backend::setActivity(const QString &output)
{
    QStringList details;
    QList<QVariantMap> events;
    for (const auto &line : output.split('\n')) {
        if (!line.startsWith(QLatin1StringView(activityPrefix))) {
            details.append(line);
            continue;
        }
        const auto event = QJsonDocument::fromJson(line.mid(sizeof(activityPrefix) - 1).toUtf8()).object();
        if (event.value("remote").toString() != m_remote)
            continue;
        if (event.contains("status")) {
            if (m_serviceState != "active")
                continue;
            const auto state = event.value("status").toString();
            const bool fallback = event.value("periodicFallback").toBool();
            if (state == "syncing") {
                m_syncState = QStringLiteral("syncing");
                m_progressDone = qMax(0, event.value("done").toInt());
                m_progressTotal = qMax(0, event.value("total").toInt());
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
            continue;
        }
        const auto path = event.value("path").toString();
        const auto action = event.value("action").toString();
        const auto label = activityLabel(action);
        if (path.isEmpty() || label.isEmpty())
            continue;
        const auto stamp = QDateTime::fromString(event.value("time").toString(), Qt::ISODate);
        const auto uid = event.value("uid").toString();
        events.append({{"path", path}, {"action", action}, {"label", label},
                       {"time", stamp.isValid() ? QLocale().toString(stamp.toLocalTime(), QLocale::ShortFormat) : QString()},
                       {"uid", validUid(uid) ? uid : QString()}, {"folder", event.value("folder").toBool()}});
    }
    m_log = details.join('\n').trimmed();
    if (m_log.size() > 32 * 1024) {
        m_log = m_log.right(32 * 1024);
        const auto firstNewline = m_log.indexOf('\n');
        if (firstNewline >= 0)
            m_log.remove(0, firstNewline + 1);
        m_log.prepend(tr("[Earlier details omitted; preview rows are shown in Activity]\n"));
    }
    QVariantList rows;
    QSet<QPair<QString, QString>> seen;
    if (m_showingPreview) {
        for (const auto &event : events)
            rows.append(event);
    } else {
        for (auto it = events.crbegin(); it != events.crend(); ++it) {
            const auto key = qMakePair(it->value("path").toString(), it->value("action").toString());
            if (seen.contains(key))
                continue;
            seen.insert(key);
            rows.append(*it);
        }
    }
    if (rows != m_activityRows) {
        m_activityRows = std::move(rows);
        emit activityChanged();
    }
}

void Backend::openDrive(const QString &uid)
{
    if (!validUid(uid))
        return;
    auto url = QUrl(QStringLiteral("https://drive.proton.me"));
    url.setPath('/' + QString(uid).replace('~', '/'));
    if (!QDesktopServices::openUrl(url)) {
        m_status = tr("Could not open Proton Drive in your browser.");
        emit changed();
    }
}

void Backend::openDriveWeb()
{
    if (!QDesktopServices::openUrl(QUrl(QStringLiteral("https://drive.proton.me")))) {
        m_status = tr("Could not open Proton Drive in your browser.");
        emit changed();
    }
}

void Backend::openLocalFolder()
{
    if (m_folder.isEmpty() || !QFileInfo(m_folder).isDir())
        return;
    if (!QDesktopServices::openUrl(QUrl::fromLocalFile(m_folder))) {
        m_status = tr("Could not open the local folder.");
        emit changed();
    }
}

void Backend::finish(const QString &status)
{
    m_status = status;
    m_busy = false;
    emit changed();
}
