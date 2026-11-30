QT += core gui widgets qml quick quickcontrols2 dbus
CONFIG += c++17 release
TARGET = protondrivesync
TEMPLATE = app
HEADERS += src/backend.h src/theme.h src/tray.h
SOURCES += src/main.cpp src/backend.cpp src/tray.cpp
RESOURCES += src/resources.qrc
