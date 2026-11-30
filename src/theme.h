#pragma once
#include <QColor>
#include <QObject>

class Theme : public QObject {
    Q_OBJECT
    Q_PROPERTY(QColor accent READ accent CONSTANT)
    Q_PROPERTY(QColor accentForeground READ accentForeground CONSTANT)
    Q_PROPERTY(int radius READ radius CONSTANT)
public:
    using QObject::QObject;
    QColor accent() const { return QColor("#b9a9ff"); }
    QColor accentForeground() const { return Qt::black; }
    int radius() const { return 12; }
};
