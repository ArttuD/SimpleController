#include "camerawidget.h"

#include <QFrame>
#include <QWidget>

#include <QVBoxLayout>
#include <QHBoxLayout>
#include <QPushButton>

cameraWidget::cameraWidget(QWidget *parent)
    : QFrame(parent)
{
    // Create layouts, buttons, and the preview label here.
}


void cameraWidget::cfg_ui(){

    auto *mainLayout = new QHBoxLayout(this);

}

void cfg_buttons(QWidget *parent){

    auto *actions = new QVBoxLayout();
    auto *startStreamButton = new QPushButton(QStringLiteral("Start Stream"), parent);
    actions->addWidget(startStreamButton);
    auto *startStopStreamButton = new QPushButton(QStringLiteral("Stop Stream"), parent);
    actions->addWidget(startStopStreamButton);
    auto *captureButton = new QPushButton(QStringLiteral("Capture Image"), parent);
    actions->addWidget(captureButton);
    auto *startRecordButton = new QPushButton(QStringLiteral("Start Record"), parent);
    actions->addWidget(startRecordButton);
    auto *stopRecordButton = new QPushButton(QStringLiteral("Stop Record"), parent);
    actions->addWidget(stopRecordButton);

    actions->addStretch();
}

