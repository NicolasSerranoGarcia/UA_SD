#include "gui/enrollment.hpp"

#include "app/app.hpp"
#include "registry/enrollment.hpp"
#include <QDialog>
#include <QDialogButtonBox>
#include <QFormLayout>
#include <QLabel>
#include <QMessageBox>
#include <QMetaObject>
#include <QPushButton>
#include <thread>

namespace gui {

int runEnrollmentDialog(const app::Options &options) {
    const registry::Enrollment enrollment(options);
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

    auto *buttons = new QDialogButtonBox(QDialogButtonBox::Close);
    auto *registerButton = buttons->addButton("Register", QDialogButtonBox::ActionRole);
    registerButton->setObjectName("registerStation");
    auto *revokeButton = buttons->addButton("Deregister", QDialogButtonBox::ActionRole);
    revokeButton->setObjectName("deregisterStation");
    auto *refresh = buttons->addButton("Refresh status", QDialogButtonBox::ActionRole);
    refresh->setObjectName("refreshEnrollment");
    auto *renew = buttons->addButton("Renew token", QDialogButtonBox::ActionRole);
    renew->setObjectName("renewToken");
    QObject::connect(buttons, &QDialogButtonBox::rejected, &dialog, &QDialog::reject);
    layout->addRow(buttons);

    QPushButton *authenticate = nullptr;
    QPushButton *registerAndAuthenticate = nullptr;
    QLabel *monitorStatus = nullptr;
    if (!options.centralApiUrl.empty()) {
        monitorStatus = new QLabel("Authenticate to start monitoring.");
        monitorStatus->setObjectName("secureMonitoringStatus");
        monitorStatus->setTextFormat(Qt::PlainText);
        monitorStatus->setWordWrap(true);
        layout->addRow("Monitoring", monitorStatus);
        auto *authButtons = new QDialogButtonBox;
        authenticate = authButtons->addButton("Authenticate", QDialogButtonBox::ActionRole);
        authenticate->setObjectName("authenticateStation");
        registerAndAuthenticate = authButtons->addButton("Register and authenticate", QDialogButtonBox::ActionRole);
        registerAndAuthenticate->setObjectName("registerAndAuthenticateStation");
        layout->addRow(authButtons);
    }
    dialog.resize(500, dialog.sizeHint().height());

    std::uint64_t monitoringGeneration = 0;
    std::jthread monitoring;
    std::jthread worker;
    const auto retireMonitoring = [&] {
        ++monitoringGeneration;
        auto retiring = std::move(monitoring);
        retiring.request_stop();
        if (monitorStatus)
            monitorStatus->setText("Authenticate to start monitoring.");
        return retiring;
    };
    const auto setBusy = [&](bool busy) {
        registerButton->setEnabled(!busy);
        revokeButton->setEnabled(!busy);
        refresh->setEnabled(!busy);
        renew->setEnabled(!busy);
        if (authenticate) {
            authenticate->setEnabled(!busy);
            registerAndAuthenticate->setEnabled(!busy);
        }
    };
    const auto startMonitoring = [&](nap::SessionKey sessionKey) {
        status->setText("Authenticated with Central.");
        monitorStatus->setText("Starting secure monitoring…");
        monitoring = std::jthread([&, generation = monitoringGeneration,
                                     sessionKey = std::move(sessionKey)](std::stop_token stop) mutable {
            const auto publish = [&](const app::Status &state) {
                QMetaObject::invokeMethod(&dialog, [&, state, generation] {
                    if (generation != monitoringGeneration)
                        return;
                    if (state.phase == app::Phase::Failed)
                        monitorStatus->setText(QString::fromStdString(state.lastError));
                    else if (!state.centralError.empty())
                        monitorStatus->setText(QString::fromStdString(state.centralError));
                    else
                        monitorStatus->setText(state.centralAvailable ? "Secure NAP connected." :
                                               "Waiting for Engine and Central…");
                }, Qt::QueuedConnection);
            };
            try {
                (void)app::run(options, stop, publish, std::move(sessionKey));
            } catch (const std::exception &) {
                app::Status failed;
                failed.phase = app::Phase::Failed;
                failed.lastError = "Secure monitoring stopped. Check Engine and Central, then authenticate again.";
                publish(failed);
            }
        });
    };
    const auto runAuthentication = [&](bool registerFirst) {
        setBusy(true);
        status->setText("Authenticating with Central…");
        worker = std::jthread([&, registerFirst] {
            auto result = enrollment.authenticate(registerFirst);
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
    const auto run = [&](registry::Action action) {
        setBusy(true);
        status->setText("Contacting Registry…");
        auto retiring = action == registry::Action::Deregister ? retireMonitoring() : std::jthread{};
        worker = std::jthread([&, action, retiring = std::move(retiring)]() mutable {
            if (retiring.joinable())
                retiring.join();
            const auto result = QString::fromStdString(enrollment.perform(action));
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
            run(registry::Action::Deregister);
    });
    QObject::connect(refresh, &QPushButton::clicked, &dialog, [&] { run(registry::Action::Verify); });
    QObject::connect(renew, &QPushButton::clicked, &dialog, [&] { run(registry::Action::Renew); });
    if (authenticate) {
        QObject::connect(authenticate, &QPushButton::clicked, &dialog, [&] { runAuthentication(false); });
        QObject::connect(registerAndAuthenticate, &QPushButton::clicked, &dialog, [&] { runAuthentication(true); });
    }
    run(registry::Action::Verify);
    dialog.exec();
    worker.join();
    auto retiring = retireMonitoring();
    if (retiring.joinable())
        retiring.join();
    return 0;
}

} // namespace gui
