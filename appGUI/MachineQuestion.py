"""A Yes/No question beside the machine: it does not block the Stop buttons or the E-Stop key of the Sender."""

from PyQt6 import QtCore, QtWidgets, sip

# the questions that are open now: (parent, title)
_open_questions = set()


def ask_beside_stop(parent, title, text, timeout_ms=0):
    """
    Ask with a box that is not modal, so that the operator can use the rest of the application. The default is No;
    Esc and the close button are No too.

    The answer can come after the operator changed something: the caller checks again that the action is still
    allowed.

    :param timeout_ms:  close the question after this time; 0 waits for the operator
    :return:            True for Yes. False for No, for a closed application or parent, and if the question of the
                        same caller (parent and title) is open already. None if the time ended.
    """
    key = (id(parent), title)
    if key in _open_questions:
        return False
    buttons = QtWidgets.QMessageBox.StandardButton
    box = QtWidgets.QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(buttons.Yes | buttons.No)
    box.setDefaultButton(buttons.No)
    box.setEscapeButton(buttons.No)
    box.setWindowModality(QtCore.Qt.WindowModality.NonModal)
    loop = QtCore.QEventLoop()
    box.finished.connect(loop.quit)
    box.destroyed.connect(loop.quit)    # the parent was deleted
    expired = []
    if timeout_ms:
        timer = QtCore.QTimer(box)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: (expired.append(True), box.reject()))
        timer.start(timeout_ms)
    _open_questions.add(key)
    try:
        box.show()
        loop.exec()     # a quit of the application ends this loop too
    finally:
        _open_questions.discard(key)
    if sip.isdeleted(box):
        return False
    approved = box.clickedButton() == box.button(buttons.Yes)
    box.hide()
    box.deleteLater()
    return None if expired else approved
