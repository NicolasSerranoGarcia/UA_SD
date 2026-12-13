#include "app/options.hpp"
#include "gui/enrollment.hpp"

#include <QApplication>
#include <QDialog>
#include <QDialogButtonBox>
#include <QElapsedTimer>
#include <QLabel>
#include <QMessageBox>
#include <QPushButton>
#include <QSpinBox>
#include <QTimer>
#include <iostream>

int main(int argc, char *argv[]) {
    const auto options = app::parseOptions(argc, argv, std::cerr);
    if (!options || !*options)
        return 1;
    QApplication app(argc, argv);
    const bool secure = !(**options).centralApiUrl.empty();
    QElapsedTimer deadline;
    deadline.start();
    QTimer timer;
    int stage = 0;
    bool connectionsChecked = false;
    QObject::connect(&timer, &QTimer::timeout, &app, [&] {
        auto *dialog = qobject_cast<QDialog *>(QApplication::activeModalWidget());
        if (!dialog)
            return;
        if (deadline.elapsed() > 15000) {
            dialog->reject();
            return;
        }
        if (auto *confirmation = qobject_cast<QMessageBox *>(dialog)) {
            confirmation->button(QMessageBox::Yes)->click();
            return;
        }
        if (auto *port = dialog->findChild<QSpinBox *>("centralNapPort")) {
            if (!secure)
                port->setValue(40932);
            connectionsChecked = true;
            dialog->findChild<QDialogButtonBox *>()->button(QDialogButtonBox::Save)->click();
            return;
        }
        const auto *status = dialog->findChild<QLabel *>("registryStatus");
        if (!status)
            return;
        if (stage == 0 && !connectionsChecked && status->text().startsWith("Not registered.")) {
            auto *connections = dialog->findChild<QPushButton *>("connections");
            if (!connections) {
                dialog->reject();
                return;
            }
            QTimer::singleShot(0, connections, &QPushButton::click);
            return;
        }
        if (secure) {
            if (stage == 0 && status->text().startsWith("Not registered.")) {
                auto *button = dialog->findChild<QPushButton *>("registerAndAuthenticateStation");
                if (!button || !dialog->findChild<QPushButton *>("authenticateStation")) {
                    dialog->reject();
                    return;
                }
                stage = 1;
                QTimer::singleShot(0, button, &QPushButton::click);
            } else if (stage == 1) {
                const auto *connection = dialog->findChild<QLabel *>("secureMonitoringStatus");
                if (connection && connection->text() == "Secure NAP connected.") {
                    stage = 5;
                    dialog->accept();
                }
            }
            return;
        }
        if (stage == 0 && status->text().startsWith("Not registered.")) {
            stage = 1;
            auto *button = dialog->findChild<QPushButton *>("registerStation");
            QTimer::singleShot(0, button, &QPushButton::click);
        } else if (stage == 1 && status->text().startsWith("Registered.")) {
            stage = 2;
            auto *button = dialog->findChild<QPushButton *>("refreshEnrollment");
            QTimer::singleShot(0, button, &QPushButton::click);
        } else if (stage == 2 && status->text().startsWith("Access token expired or invalid.")) {
            auto *button = dialog->findChild<QPushButton *>("renewToken");
            if (!button) {
                dialog->reject();
                return;
            }
            stage = 3;
            QTimer::singleShot(0, button, &QPushButton::click);
        } else if (stage == 3 && status->text().startsWith("Token renewed.")) {
            stage = 4;
            auto *button = dialog->findChild<QPushButton *>("deregisterStation");
            QTimer::singleShot(0, button, &QPushButton::click);
        } else if (stage == 4 && status->text().startsWith("Deregistered.")) {
            stage = 5;
            dialog->accept();
        }
    });
    timer.start(25);
    gui::runEnrollmentDialog(**options);
    if (stage != 5) {
        std::cerr << "Qt Registry flow did not complete. Stage: " << stage << '\n';
        return 1;
    }
    return 0;
}
