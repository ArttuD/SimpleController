import csv
import queue
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from time import monotonic

import numpy as np

import cv2
import pypylon.genicam as genicam
import pypylon.pylon as pylon
from PyQt6.QtCore import QThread, QTimer, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QCloseEvent, QImage, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMainWindow,
    QPushButton, QSizePolicy, QTabWidget, QVBoxLayout, QWidget,
)


class CameraClient(QThread):

    latest_frame = pyqtSignal(QImage)
    
    connection_changed = pyqtSignal(bool)
    streaming_changed = pyqtSignal(bool)
    recording_changed = pyqtSignal(bool)
    measurement_changed = pyqtSignal(bool)

    status_changed = pyqtSignal(str)
    file_saved = pyqtSignal(str)

    error = pyqtSignal(str)

    def __init__(self, parent, camera_index, camera_config):
        super().__init__(parent)
        self.parent = parent
        self.camera_index = camera_index
        self.camera_config = camera_config

        self.save_path = parent.save_path
        self.filename_prefix = parent.prefix_name

        self.update_rate = self.camera_config.get("update_rate", 20.0)

        self.IsMeasuring = False
        self._frame_count = 0

        self._commands = Queue()
        self._camera = self._writer = self._recording_path = self._latest_frame = self._capture_deadline = None
        self.measurement_config = {"length": 60, "sync_time_cpu": None}

        self.cameraStamps = None

    def _connect_camera(self):

        factory = pylon.TlFactory.GetInstance()

        serial = str(self.camera_config.get("camera_serial", ""))
        model = self.camera_config.get("camera_model", "")

        matches = [
            device for device in factory.EnumerateDevices()
            if (not serial or device.GetSerialNumber() == serial)
            and (not model or device.GetModelName() == model)
        ]
        if not matches:
            print("No matching Basler camera found. Check power, connection and configuration.")
            print("using first available camera.")
            matches = factory.EnumerateDevices()  # Use the first available camera.
        if len(matches) != 1:
            raise RuntimeError("Multiple cameras match. Set camera_serial in the configuration.")

        self._camera = pylon.InstantCamera(factory.CreateDevice(matches[0]))
        self._camera.Open()
        self.node_map = self._camera.GetNodeMap()

        self.cfg_camera(self.camera_config.get("cameraDefault", {}))

        self.connection_changed.emit(True)
        self.status_changed.emit(f"Camera connected to {self.camera_config.get('name', '')}.")

    def cfg_camera(self, parameters):

        frame_rate = parameters.get("AcquisitionFrameRate", parameters.get("FrameRate"))
        if frame_rate is not None:
            if frame_rate <= 0:
                raise ValueError("Camera frame rate must be greater than zero.")
            self._camera.AcquisitionFrameRateEnable = True
            self._camera.AcquisitionFrameRate = frame_rate
        self._fps = float(self._camera.AcquisitionFrameRate.Value)
        if self._fps <= 0:
            raise ValueError("Camera frame rate must be greater than zero.")

        for key, value in parameters.items():
            if key == "ExposureTime":
                self._camera.ExposureTime = min(value, 1e6 / self._fps)

            elif key == "Width":
                self._camera.Width = value
            elif key == "Height":
                self._camera.Height = value
            elif key == "PixelFormat":
                self._camera.PixelFormat = value

    def run(self):

        self._latest_frame = None
        self._capture_deadline = None
        self._last_preview = 0.0

        while True:
            try:
                self._commands.get_nowait()
            except queue.Empty:
                break

        try: 
            if self.isInterruptionRequested():
                return
            
            self._connect_camera()

            if self.isInterruptionRequested():
                return

            converter = pylon.ImageFormatConverter()
            converter.OutputPixelFormat = self.select_converter_type()
            converter.OutputBitAlignment = pylon.OutputBitAlignment_MsbAligned

            self._camera.StartGrabbing(pylon.GrabStrategy_OneByOne)
            self.streaming_changed.emit(True)
            self.status_changed.emit("Streaming started.")

            while not self.isInterruptionRequested():
                if self._camera.IsCameraDeviceRemoved():
                    raise RuntimeError("Camera disconnected. Check the cable and power, then restart streaming.")

                self._process_commands()

                if self.isInterruptionRequested():
                    break
                if not self._camera.IsGrabbing():
                    raise RuntimeError("Camera stopped grabbing unexpectedly.")

                result = self._camera.RetrieveResult(200, pylon.TimeoutHandling_Return)

                if result is not None and result.IsValid():
                    try:
                        if not result.GrabSucceeded():
                            raise RuntimeError(f"Camera acquisition failed: {result.ErrorDescription}")
                        
                        self._latest_frame = converter.Convert(result).GetArray().copy()
                        camera_stamp = result.TimeStamp
                    finally:
                        result.Release()

                    if self.IsMeasuring:
                        frame_stamp = monotonic()
                        self._process_frame_measurement(self._latest_frame, frame_stamp, camera_stamp)
                    else:
                        self._process_frame(self._latest_frame)

                if self._capture_deadline is not None and monotonic() >= self._capture_deadline:
                    self._capture_deadline = None
                    self.error.emit("Timed out waiting for a new frame to capture.")

        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            self.streaming_changed.emit(False)
            self.connection_changed.emit(False)
            if self.IsMeasuring:
                self._stop_measurement()
            else:
                self._stop_recording()

            self._capture_deadline = None
            if self._camera is not None:
                try:
                    if self._camera.IsGrabbing():
                        self._camera.StopGrabbing()
                except Exception as exc:
                    self.error.emit(f"Could not stop acquisition: {exc}")
                finally:
                    try:
                        self._camera.Close()
                    except Exception as exc:
                        self.error.emit(f"Could not close camera: {exc}")
                    self._camera = None
                    
            self._latest_frame = None

    @pyqtSlot()
    def start(self):
        super().start()

    @pyqtSlot()
    def stop(self):
        self.requestInterruption()

    def shutdown(self):
        """Request cleanup without blocking; finished signals completion."""
        self.stop()
        return not self.isRunning()

    @pyqtSlot()
    def capture_image(self):
        self._commands.put("capture_latest")

    @pyqtSlot()
    def start_recording(self):
        self._commands.put("start_recording")

    @pyqtSlot()
    def stop_recording(self):
        self._commands.put("stop_recording")

    @pyqtSlot(dict)
    def start_measurement(self, measurement_config):
        self._commands.put(("start_measurement", measurement_config.copy()))

    @pyqtSlot()
    def stop_measurement(self):
        self._commands.put("stop_measurement")

    def _process_commands(self):

        while not self.isInterruptionRequested():
            try:
                command = self._commands.get_nowait()
            except Empty:
                return
            try:
                measurement_config = None
                if isinstance(command, tuple):
                    command, measurement_config = command
                if command == "capture_latest":
                    self._capture_deadline = monotonic() + 5.0
                elif command == "start_recording":
                    self._start_recording()
                elif command == "stop_recording":
                    if self.IsMeasuring:
                        raise RuntimeError("Use Stop Measurement to finish the active measurement.")
                    self._stop_recording()
                elif command == "start_measurement":
                    self.update_rate = 10 #saveCPU
                    self._start_measurement(measurement_config)
                elif command == "stop_measurement":
                    self._stop_measurement()
                    self.update_rate = self.camera_config.get("update_rate", 20.0)
            except Exception as exc:
                self.error.emit(str(exc))

    def _process_frame_measurement(self, frame, frame_stamp, camera_stamp):

        self._process_frame(frame)
        if not self.IsMeasuring:
            return

        frame_stamp = frame_stamp - self.measurement_config["sync_time_cpu"]
        self.cameraStamps[:, self._frame_count] = [frame_stamp, camera_stamp]

        self._frame_count += 1
        if self._frame_count%50 == 0:
            self.status_changed.emit(f"Processed {self._frame_count}/{self.cameraStamps.shape[1]} frames.")

        if self._frame_count >= self.cameraStamps.shape[1]:
            if self.measurement_config["length"] is None:
                self.cameraStamps = np.concatenate(
                    (self.cameraStamps, np.zeros_like(self.cameraStamps)), axis=1
                )
            else:
                self._stop_measurement()

    def _process_frame(self, frame):

        if self._writer is not None:
            try:
                self._writer.write(frame)
            except Exception as exc:
                if self.IsMeasuring:
                    self._stop_measurement()
                else:
                    self._stop_recording()
                self.error.emit(f"Recording failed: {exc}")

        if self._capture_deadline is not None:
            self._capture_deadline = None
            try:
                self._save_image(frame)
            except Exception as exc:
                self.error.emit(str(exc))

        now = monotonic()

        if now - self._last_preview >= 1 / self.update_rate:

            height, width = frame.shape[:2]
            image = QImage(frame.data, width, height, frame.strides[0], QImage.Format.Format_BGR888).copy()
            
            self.latest_frame.emit(image)
            self._last_preview = now

    def _new_path(self, suffix):
        self.save_path.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        return self.save_path / f"{self.filename_prefix}_{stamp}{suffix}"

    def _save_image(self, frame):
        if frame is None:
            raise RuntimeError("No frame is available yet.")
        
        path = self._new_path(".png")
        ok, encoded = cv2.imencode(".png", frame)
        if not ok:
            raise RuntimeError("Could not encode captured image.")
        encoded.tofile(str(path))  # Supports non-ASCII Windows paths.
        self.file_saved.emit(str(path))

    def _start_measurement(self, measurement_config):

        if self._writer is not None:
            raise RuntimeError("Stop the active recording or measurement before measuring.")
        if self._latest_frame is None:
            raise RuntimeError("Wait for the first camera frame before measuring.")

        length = measurement_config["length"]
        if length is not None:
            length = float(length)
        sync_time = float(measurement_config["sync_time_cpu"])
        if (length is not None and (not np.isfinite(length) or length <= 0)) or not np.isfinite(sync_time):
            raise ValueError("Measurement requires a positive finite length and a finite CPU sync time.")
        frame_count = max(1, int(np.ceil((60 if length is None else length) * self._fps)))
        camera_stamps = np.zeros((2, frame_count), float)
        height, width = self._latest_frame.shape[:2]

        path = self._new_path("_recording.mp4")
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), self._fps, (width, height))
        if not writer.isOpened():
            writer.release()
            raise RuntimeError(f"Could not open recording file: {path}")

        self.IsMeasuring = True

        self._writer = writer
        self._recording_path = path
        self.measurement_config = {"length": length, "sync_time_cpu": sync_time}
        self._frame_count = 0
        self.cameraStamps = camera_stamps
        self.measurement_changed.emit(True)
        self.status_changed.emit(f"Recording to {path}")

    def _stop_measurement(self):
        """Save recorded timestamps: CPU seconds since sync, then raw camera ticks."""

        if not self.IsMeasuring:
            return
        
        writer, path = self._writer, self._recording_path
        stamps = self.cameraStamps[:, :self._frame_count]
        self._writer = None
        self._recording_path = None
        self.cameraStamps = None
        self.IsMeasuring = False
        self._frame_count = 0

        try:
            writer.release()
            self.file_saved.emit(str(path))
        except Exception as exc:
            self.error.emit(f"Could not finalize recording: {exc}")

        try:
            csv_path = path.with_suffix(".csv")
            with open(csv_path, "w", newline="") as csvfile:
                csv_writer = csv.writer(csvfile, delimiter=",")
                csv_writer.writerow(["time_CPU", "time_camera"])
                csv_writer.writerows(stamps.T)

            self.file_saved.emit(str(csv_path))
        except Exception as exc:
            self.error.emit(f"Could not save measurement timestamps: {exc}")
        finally:
            self.measurement_changed.emit(False)
        
    def _start_recording(self):

        if self.IsMeasuring:
            raise RuntimeError("Stop the active measurement before starting a recording.")
        if self._writer is not None:
            return
        if self._latest_frame is None:
            raise RuntimeError("Wait for the first camera frame before recording.")
        
        height, width = self._latest_frame.shape[:2]
        path = self._new_path(".mp4")
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), self._fps, (width, height))

        if not writer.isOpened():
            writer.release()
            raise RuntimeError(f"Could not open recording file: {path}")
        
        self._writer = writer
        self._recording_path = path
        self.recording_changed.emit(True)
        self.status_changed.emit(f"Recording to {path}")

    def _stop_recording(self):
        if self._writer is None:
            return
        
        writer, path = self._writer, self._recording_path
        self._writer = None
        self._recording_path = None

        try:
            writer.release()
            self.file_saved.emit(str(path))
        except Exception as exc:
            self.error.emit(f"Could not finalize recording: {exc}")
        finally:
            self.recording_changed.emit(False)

    def select_converter_type(self):
        # Preview, image saving and video recording all consume BGR frames.
        return pylon.PixelType_BGR8packed

class CameraWidget(QFrame):

    camera_start = pyqtSignal()
    camera_stop = pyqtSignal()
    camera_capture_image = pyqtSignal()
    camera_start_recording = pyqtSignal()
    camera_stop_recording = pyqtSignal()

    is_connected = pyqtSignal(bool)

    camera_trigger_measurement = pyqtSignal(dict)
    camera_stop_measurement = pyqtSignal()

    def __init__(self, parent, camera_index):
        super().__init__(parent)
        self.setObjectName("cameraPanel")
        self.setStyleSheet("QWidget#cameraPanel {border: 1px solid #64748b; border-radius: 8px;}")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.camera_config = parent.config["basler_camera"]
        self.camera_index = camera_index
        self.cameraID = self.camera_config.get("name", "")
        self.save_path = parent.save_path
        self.prefix_name = f"cam_{self.cameraID}_{self.camera_index}"
        self._connected = self._streaming = self._busy = self._has_frame = self._closing = False
        self.saveStream = False
        self._measuring = False
        self._pending_measurement = None
        self._measurement_settings = {"length": 60}
        self._measurement_dispatched = False

        self._measurement_start_timer = QTimer(self)
        self._measurement_start_timer.setSingleShot(True)
        self._measurement_start_timer.setInterval(5000)
        self._measurement_start_timer.timeout.connect(self._measurement_start_timed_out)
        self._preview = QImage()

        self.init_ui()

        self.cfg_cameraClient()
        self._set_controls()

        # self.

    def init_ui(self):
        self.mainLayout = QVBoxLayout(self)
        self.mainLayout.setContentsMargins(12, 12, 12, 12)
        self.mainLayout.setSpacing(8)


        self.set_layouts()

    def set_layouts(self):
        self.titleLabel = QLabel(self.camera_config.get("name", f"Camera {self.camera_index}"))
        self.mainLayout.addWidget(self.titleLabel)

        self.cfg_buttons()
        self.mainLayout.addLayout(self.buttonsLayout)

        self.cfg_videoLayout()
        self.mainLayout.addLayout(self.videoLayout, stretch=1)

        self.statusLabel = QLabel("Ready to start streaming.")
        self.statusLabel.setWordWrap(True)
        self.mainLayout.addWidget(self.statusLabel)

    def cfg_buttons(self):
        self.buttonsLayout = QHBoxLayout()
        for attribute, text, callback in (
            ("startButton", "Start Streaming", self.start),
            ("stopButton", "Stop Streaming", self.stop),
            ("capImgButton", "Capture Image", self.capture_image),
            ("startRecButton", "Start Recording", self.start_recording),
            ("stopRecButton", "Stop Recording", self.stop_recording),
            ("triggerMeasurement", "Trigger Measurement", self.start_measurement),
            ("stopMeasurement", "Stop Measurement", self.stop_measurement)
        ):
            button = QPushButton(text)
            button.clicked.connect(callback)
            setattr(self, attribute, button)
            self.buttonsLayout.addWidget(button)

        self.capImgButton.setToolTip("Save the latest acquired frame.")

    def cfg_videoLayout(self):
        self.videoLayout = QVBoxLayout()
        self.streamLabel = QLabel("Waiting for camera...")
        self.streamLabel.setMinimumSize(640, 360)
        self.streamLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.streamLabel.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.videoLayout.addWidget(self.streamLabel)


    def start(self):
        if self._closing or self._busy or self.cameraClient.isRunning():
            return
        
        self._busy = True
        self._has_frame = False
        self.statusLabel.setText("Starting camera...")
        self._set_controls()

        self.camera_start.emit()

    def stop(self):
        self._clear_pending_measurement()
        if not self.cameraClient.isRunning():
            self._busy = False
            self._set_controls()
            return
        self._busy = True
        self._has_frame = False
        self.statusLabel.setText("Stopping camera...")
        self._set_controls()

        self.camera_stop.emit()

    def capture_image(self):
        self.camera_capture_image.emit()

    def start_recording(self):
        self.camera_start_recording.emit()

    def stop_recording(self):
        self.camera_stop_recording.emit()

    def start_measurement(self):
        if self._pending_measurement is not None:
            return
        if self._closing or self._measuring or self.saveStream:
            self._show_error("Cannot start measurement while closing, recording or measuring.")
            return
        if self._busy and (
            not self.cameraClient.isRunning() or self.cameraClient.isInterruptionRequested()
        ):
            self._show_error("Cannot start measurement while the camera is stopping.")
            return

        self._pending_measurement = self._measurement_settings.copy()
        self._pending_measurement.setdefault("sync_time_cpu", monotonic())
        self._measurement_start_timer.start()
        
        if not self.cameraClient.isRunning():
            self.start()

        self._start_pending_measurement()
        self._set_controls()

    def _start_pending_measurement(self):
        if (
            self._pending_measurement is None or self._measurement_dispatched
            or self._closing or self._busy or not self._connected
            or not self._streaming or not self._has_frame
            or not self.cameraClient.isRunning()
        ):
            return
        self._measurement_dispatched = True
        self.camera_trigger_measurement.emit(self._pending_measurement)

    def _clear_pending_measurement(self):
        self._measurement_start_timer.stop()
        self._pending_measurement = None
        self._measurement_dispatched = False

    def set_measurement_settings(self, setting):
        self._measurement_settings = setting.copy()

    @pyqtSlot()
    def _measurement_start_timed_out(self):
        if self._measurement_dispatched:
            self.camera_stop_measurement.emit()

        self._show_error("Timed out waiting for the camera to start measurement.")

    def stop_measurement(self):
        self._clear_pending_measurement()
        self.camera_stop_measurement.emit()
        self._set_controls()

    @pyqtSlot(QImage)
    def get_current_frame(self, image):
        self._preview = image
        self._has_frame = True

        self._render_preview()
        self._start_pending_measurement()
        self._set_controls()

    def _render_preview(self):
        if not self._preview.isNull():
            self.streamLabel.setPixmap(QPixmap.fromImage(self._preview).scaled(
                self.streamLabel.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))

    @pyqtSlot(bool)
    def _connection_changed(self, connected):
        self._connected = connected
        self.is_connected.emit(connected)
        self._set_controls()

    @pyqtSlot(bool)
    def _streaming_changed(self, streaming):
        self._streaming = streaming
        if streaming and not self.cameraClient.isInterruptionRequested():
            self._busy = False
        elif not streaming:
            self._busy = True
            self._has_frame = False
        self._set_controls()

    @pyqtSlot(bool)
    def _recording_changed(self, recording):
        self.saveStream = recording
        self._set_controls()

    @pyqtSlot(bool)
    def _measurement_changed(self, measuring):
        self._clear_pending_measurement()
        self._measuring = measuring
        self._set_controls()

    @pyqtSlot(str)
    def _show_error(self, message):
        self._clear_pending_measurement()
        self.statusLabel.setText(f"Error: {message}")
        self._set_controls()

    @pyqtSlot(str)
    def _file_saved(self, path):
        if not self.statusLabel.text().startswith("Error:"):
            self.statusLabel.setText(f"Saved: {path}")

    @pyqtSlot()
    def _worker_finished(self):
        self._clear_pending_measurement()
        self._busy = self._streaming = self._connected = self.saveStream = self._has_frame = False
        self._measuring = False
        self._preview = QImage()
        self.streamLabel.clear()
        self.streamLabel.setText("Camera disconnected.")
        if not self.statusLabel.text().startswith(("Error:", "Saved:")):
            self.statusLabel.setText("Camera disconnected.")
        self._set_controls()


    def cfg_cameraClient(self):
        self.cameraClient = CameraClient(self, self.camera_index, self.camera_config)

        self.camera_start.connect(self.cameraClient.start)
        self.camera_stop.connect(self.cameraClient.stop)
        self.camera_capture_image.connect(self.cameraClient.capture_image)
        self.camera_start_recording.connect(self.cameraClient.start_recording)
        self.camera_stop_recording.connect(self.cameraClient.stop_recording)
        self.camera_trigger_measurement.connect(self.cameraClient.start_measurement)
        self.camera_stop_measurement.connect(self.cameraClient.stop_measurement)

        self.cameraClient.latest_frame.connect(self.get_current_frame)
        self.cameraClient.connection_changed.connect(self._connection_changed)
        self.cameraClient.streaming_changed.connect(self._streaming_changed)
        self.cameraClient.recording_changed.connect(self._recording_changed)
        self.cameraClient.measurement_changed.connect(self._measurement_changed)
        self.cameraClient.status_changed.connect(self.statusLabel.setText)
        self.cameraClient.error.connect(self._show_error)
        self.cameraClient.file_saved.connect(self._file_saved)
        self.cameraClient.finished.connect(self._worker_finished)

    def _set_controls(self):

        idle = not self._closing and not self._busy
        usable = idle and self._connected and self._streaming

        self.startButton.setEnabled(idle and not self.cameraClient.isRunning())
        self.stopButton.setEnabled(not self._closing and self.cameraClient.isRunning() and not self._busy)
        self.capImgButton.setEnabled(usable and self._has_frame and not self._measuring)
        pending = self._pending_measurement is not None
        self.startRecButton.setEnabled(usable and self._has_frame and not self.saveStream and not self._measuring and not pending)
        self.stopRecButton.setEnabled(usable and self.saveStream and not self._measuring)
        self.triggerMeasurement.setEnabled(
            idle and not self.saveStream and not self._measuring and not pending
            and (not self.cameraClient.isRunning() or (usable and self._has_frame))
        )
        self.stopMeasurement.setEnabled(not self._closing and (self._measuring or pending))


    def shutdown(self):
        self._clear_pending_measurement()
        self._closing = True
        self._set_controls()
        if not self.cameraClient.shutdown():
            self.statusLabel.setText("Waiting for camera cleanup...")
            return False
        return True

    def closeEvent(self, event: QCloseEvent):
        if self.shutdown():
            event.accept()
        else:
            event.ignore()

    # def set_parameters(self, parameters):

    #     for key, value in parameters.items():
    #         if key == "FrameRate":
    #             self.camera_config["cameraDefault"]["AcquisitionFrameRate"] = value
    #         elif key == "ExposureTime":
    #             if parameters.get("ExposureTime")*1e-6 < 1/parameters.get("FrameRate"):
    #                 value = value 
    #             else:
    #                 value = 1/parameters.get("FrameRate")
    #                 value *= 1e6  # Convert from seconds to microseconds.
    #             self.camera_config["cameraDefault"]["ExposureTime"] = value
    #         elif key == "Width":
    #             self.camera_config["cameraDefault"]["Width"] = value
    #         elif key == "Height":
    #             self.camera_config["cameraDefault"]["Height"] = value
    #         elif key == "PixelFormat":
    #             self.camera_config["cameraDefault"]["PixelFormat"] = value
            