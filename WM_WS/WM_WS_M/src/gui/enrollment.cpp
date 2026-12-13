#include "gui/enrollment.hpp"

#include "app/app.hpp"
#include "app/endpoints.hpp"
#include "logging.hpp"
#include "registry/enrollment.hpp"
#include <QDialog>
#include <QDialogButtonBox>
#include <QFormLayout>
#include <QLabel>
#include <QLineEdit>
#include <QMessageBox>
#include <QMetaObject>
#include <QPushButton>
#include <QSpinBox>
#include <ninttp/socket/error/socket_error.hpp>
#include <thread>

namespace gui {

int runEnrollmentDialog(const app::Options &startup) {
    auto options = startup;
    app::loadEndpoints(options);
    QDialog dialog;
    dialog.setObjectName("registryDialog");
    dialog.setWindowTitle(QStringLiteral("Watering station enrollment"));
    auto *layout = new QFormLayout(&dialog);
    layout->addRow("Station ID", new QLabel(QString::fromStdString(options.wsId)));
    layout->addRow("City", new QLabel(QString::fromStdString(options.location)));
    auto *status = new QLabel;
    status->setObjectName("registryStatus");
    status->setTextFormat(Qt::PlainText);
    status->setWordWrap(true);
    layout->addRow("Enrollment", status);
    auto *logPath = new QLabel(QString::fromStdString(options.logFile));
    logPath->setTextFormat(Qt::PlainText);
    logPath->setTextInteractionFlags(Qt::TextSelectableByMouse);
    logPath->setWordWrap(true);
    layout->addRow("Activity log", logPath);

    auto *buttons = new QDialogButtonBox(QDialogButtonBox::Close);
    auto *registerButton = buttons->addButton("Register", QDialogButtonBox::ActionRole);
    registerButton->setObjectName("registerStation");
    auto *revokeButton = buttons->addButton("Deregister", QDialogButtonBox::ActionRole);
    revokeButton->setObjectName("deregisterStation");
    auto *refresh = buttons->addButton("Refresh status", QDialogButtonBox::ActionRole);
    refresh->setObjectName("refreshEnrollment");
    auto *renew = buttons->addButton("Renew token", QDialogButtonBox::ActionRole);
    renew->setObjectName("renewToken");
    auto *connections = buttons->addButton("Connections", QDialogButtonBox::ActionRole);
    connections->setObjectName("connections");
    QObject::connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
    layout->addRow(buttons);

    auto *monitorStatus = new QLabel;
    monitorStatus->setObjectName("secureMonitoringStatus");
    monitorStatus->setTextFormat(Qt::PlainText);
    monitorStatus->setWordWrap(true);
    layout->addRow("Monitoring", monitorStatus);
    auto *authButtons = new QDialogButtonBox;
    auto *authenticate = authButtons->addButton("Authenticate", QDialogButtonBox::ActionRole);
    authenticate->setObjectName("authenticateStation");
    auto *registerAndAuthenticate = authButtons->addButton("Register and authenticate", QDialogButtonBox::ActionRole);
    registerAndAuthenticate->setObjectName("registerAndAuthenticateStation");
    layout->addRow(authButtons);
    dialog.resize(500, dialog.sizeHint().height());

    std::uint64_t monitoringGeneration = 0;
    std::jthread monitoring;
    std::jthread worker;
    const auto showIdle = [&] {
        monitorStatus->setText(options.centralApiUrl.empty() ? "Set the Central endpoint in Connections." :
                                                                "Authenticate to start monitoring.");
    };
    showIdle();
    const auto retireMonitoring = [&] {
        ++monitoringGeneration;
        auto retiring = std::move(monitoring);
        retiring.request_stop();
        showIdle();
        return retiring;
    };
    const auto setBusy = [&](bool busy) {
        registerButton->setEnabled(!busy);
        revokeButton->setEnabled(!busy);
        refresh->setEnabled(!busy);
        renew->setEnabled(!busy);
        connections->setEnabled(!busy);
        const bool canAuthenticate = !busy && !options.centralApiUrl.empty();
        authenticate->setEnabled(canAuthenticate);
        registerAndAuthenticate->setEnabled(canAuthenticate);
    };
    const auto startMonitoring = [&](nap::SessionKey sessionKey) {
        status->setText("Authenticated with Central.");
        monitorStatus->setText("Starting secure monitoring…");
        monitoring = std::jthread([&, options, generation = monitoringGeneration,
                                     sessionKey = std::move(sessionKey)](std::stop_token stop) mutable {
            const auto publish = [&](const app::Status &state) {
                QMetaObject::invokeMethod(&dialog, [&, state, generation] {
                    if (generation != monitoringGeneration)
                        return;
                    monitorStatus->setText(app::secureMonitoringMessage(state));
                }, Qt::QueuedConnection);
            };
            const auto fail = [&](const char *detail) {
                logging::record() << "[Monitor][NAP] monitoring stopped: " << detail << std::endl;
                app::Status failed;
                failed.phase = app::Phase::Failed;
                publish(failed);
            };
            try {
                (void)app::run(options, stop, publish, std::move(sessionKey));
            } catch (const ninttp::SocketError &error) {
                fail(error.what());
            } catch (const std::exception &error) {
                fail(error.what());
            }
        });
    };
    const auto runAuthentication = [&](bool registerFirst) {
        setBusy(true);
        status->setText("Authenticating with Central…");
        worker = std::jthread([&, options, registerFirst] {
            auto result = registry::Enrollment(options).authenticate(registerFirst);
            QMetaObject::invokeMethod(&dialog, [&, result = std::move(result)]() mutable {
                if (!result) {
                    status->setText(QString::fromStdString(result.error()));
                    setBusy(false);
                    return;
                }
                if (!monitoring.joinable()) {
                    startMonitoring(std::move(*result));
                    setBusy(false);
                    return;
                }
                auto retiring = retireMonitoring();
                monitorStatus->setText("Reconnecting to Central…");
                worker = std::jthread([&, retiring = std::move(retiring), sessionKey = std::move(*result)]() mutable {
                    retiring.join();
                    QMetaObject::invokeMethod(&dialog, [&, sessionKey = std::move(sessionKey)]() mutable {
                        startMonitoring(std::move(sessionKey));
                        setBusy(false);
                    }, Qt::QueuedConnection);
                });
            }, Qt::QueuedConnection);
        });
    };
    const auto run = [&](registry::Action action, std::jthread retiring = {}) {
        setBusy(true);
        status->setText("Contacting Registry…");
        worker = std::jthread([&, options, action, retiring = std::move(retiring)]() mutable {
            if (retiring.joinable())
                retiring.join();
            const auto result = QString::fromStdString(registry::Enrollment(options).perform(action));
            QMetaObject::invokeMethod(&dialog, [&, result] {
                status->setText(result);
                setBusy(false);
            }, Qt::QueuedConnection);
        });
    };

    QObject::connect(registerButton, &QPushButton::clicked, &dialog, [&] {
        run(registry::Action::Register);
    });
    QObject::connect(revokeButton, &QPushButton::clicked, &dialog, [&] {
        if (QMessageBox::question(&dialog, "Deregister station", "Revoke this station's enrollment and credentials?",
                                  QMessageBox::Yes | QMessageBox::No, QMessageBox::No) == QMessageBox::Yes)
            run(registry::Action::Deregister, retireMonitoring());
    });
    QObject::connect(refresh, &QPushButton::clicked, &dialog, [&] { run(registry::Action::Verify); });
    QObject::connect(renew, &QPushButton::clicked, &dialog, [&] { run(registry::Action::Renew); });
    QObject::connect(authenticate, &QPushButton::clicked, &dialog, [&] { runAuthentication(false); });
    QObject::connect(registerAndAuthenticate, &QPushButton::clicked, &dialog, [&] { runAuthentication(true); });
    QObject::connect(connections, &QPushButton::clicked, &dialog, [&] {
        const auto initial = app::currentEndpoints(options);
        QDialog editor(&dialog);
        editor.setWindowTitle("Connections");
        auto *form = new QFormLayout(&editor);
        auto *registryUrl = new QLineEdit(QString::fromStdString(initial.registry));
        registryUrl->setObjectName("registryUrl");
        auto *centralApi = new QLineEdit(QString::fromStdString(initial.centralApi));
        centralApi->setObjectName("centralApiUrl");
        auto *centralHost = new QLineEdit(QString::fromStdString(initial.centralHost));
        centralHost->setObjectName("centralNapHost");
        auto *centralPort = new QSpinBox;
        centralPort->setObjectName("centralNapPort");
        centralPort->setRange(1, 65535);
        centralPort->setValue(initial.centralPort);
        form->addRow("Registry HTTPS origin", registryUrl);
        form->addRow("Central HTTPS origin", centralApi);
        form->addRow("Central NAP host", centralHost);
        form->addRow("Central NAP port", centralPort);
        auto *feedback = new QLabel;
        feedback->setTextFormat(Qt::PlainText);
        feedback->setWordWrap(true);
        form->addRow(feedback);
        auto *actions = new QDialogButtonBox(QDialogButtonBox::Save | QDialogButtonBox::Cancel);
        form->addRow(actions);
        QObject::connect(actions, &QDialogButtonBox::rejected, &editor, &QDialog::reject);
        bool changed = false;
        QObject::connect(actions, &QDialogButtonBox::accepted, &editor, [&] {
            auto result = app::saveEndpoints(options, {registryUrl->text().trimmed().toStdString(),
                centralApi->text().trimmed().toStdString(), centralHost->text().trimmed().toStdString(),
                centralPort->value()});
            if (!result) {
                feedback->setText(QString::fromStdString(result.error()));
                return;
            }
            changed = *result;
            editor.accept();
        });
        editor.resize(500, editor.sizeHint().height());
        editor.exec();
        if (changed)
            run(registry::Action::Verify, retireMonitoring());
    });
    run(registry::Action::Verify);
    dialog.exec();
    worker.join();
    auto retiring = retireMonitoring();
    if (retiring.joinable())
        retiring.join();
    return 0;
}

} // namespace gui
