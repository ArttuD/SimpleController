#ifndef CAMERAWIDGET_H
#define CAMERAWIDGET_H

#include <QFrame>

class cameraWidget : public QFrame
{
    Q_OBJECT

public:

    explicit cameraWidget(QWidget *parent = nullptr);
    void clear();

private:
    void cfg_ui();
    void cfg_layouts();
    void cfg_buttons();



public slots:
    void get_current_frame(QImage frame);
    void connection_changed(bool connected);
    void streaming_changed(bool streaming);
    void measurement_changed(bool measuring);
    void show_error(QString msg);
    void worker_finished();

signals:
    void camera_start();
    void camera_stop();
    void camera_capture();
    void camera_start_record();
    void camera_stop_record();
    void camera_start_measurement();
    void camera_stop_measurement();

    void isConnected(bool connected);

private:



};

#endif // CAMERAWIDGET_H
