
# Install on Ubuntu(-like) systems

# Install the system libraries (apt, asks for sudo) and the Python modules (in the .venv folder of the project)
install_dependencies:
	./setup_ubuntu.sh

USER_ID = $(shell id -u)
ASSET_PATH = assets/linux
SLIM_INSTALL = 0

LOCAL_PATH = $(CURDIR)
LOCAL_APPS_PATH = $(HOME)/.local/share/applications
LOCAL_BIN_PATH = $(HOME)/.local/bin
LOCAL_MAN_PATH = $(HOME)/.local/share/man/man1
LOCAL_MIME_PATH = $(HOME)/.local/share/mime

INSTALL_PATH = /usr/share/flatcam-evo
APPS_PATH = /usr/share/applications
MIME_PATH = /usr/share/mime/packages
MAN_PATH = /usr/local/share/man/man1
BIN_PATH = /usr/local/bin

.PHONY: install_dependencies install remove

install:
ifeq ($(USER_ID), 0)
	@ echo "Installing it system-wide"
	mkdir -p "$(DESTDIR)$(INSTALL_PATH)" "$(DESTDIR)$(APPS_PATH)" "$(DESTDIR)$(BIN_PATH)" "$(DESTDIR)$(MIME_PATH)" "$(DESTDIR)$(MAN_PATH)"
	cp -rf "$(LOCAL_PATH)/." "$(DESTDIR)$(INSTALL_PATH)/"
ifeq ($(SLIM_INSTALL), 1)
	rm -rf "$(DESTDIR)$(INSTALL_PATH)"/.git*
	for f in setup_ubuntu.sh environment.yml flatcam-evo.1; do rm -rf "$(DESTDIR)$(INSTALL_PATH)/$$f"; done
	for f in flatcam-evo.desktop flatcam-mime.xml; do rm -rf "$(DESTDIR)$(INSTALL_PATH)/$(ASSET_PATH)/$$f"; done
	for d in macos "Missing wheels"; do rm -rf "$(DESTDIR)$(INSTALL_PATH)/assets/$$d"; done
	for d in locale_template tests doc scripts; do rm -rf "$(DESTDIR)$(INSTALL_PATH)/$$d"; done
	find "$(DESTDIR)$(INSTALL_PATH)/locale" -type f -name "*.po" -delete
endif
	@ sed -i "s|python_script_path=.*|python_script_path="$(INSTALL_PATH)"|g" "$(DESTDIR)$(INSTALL_PATH)/$(ASSET_PATH)/flatcam-evo"
	chmod +x "$(DESTDIR)$(INSTALL_PATH)/$(ASSET_PATH)/flatcam-evo"
	ln -sf "$(INSTALL_PATH)/$(ASSET_PATH)/flatcam-evo" "$(DESTDIR)$(BIN_PATH)/flatcam-evo"	
	cp -f "$(ASSET_PATH)/flatcam-evo.desktop" "$(DESTDIR)$(APPS_PATH)/flatcam-evo.desktop"
	@ sed -i 's|Exec=.*|Exec="$(INSTALL_PATH)/$(ASSET_PATH)/flatcam-evo" %F|g' "$(DESTDIR)$(APPS_PATH)/flatcam-evo.desktop"
	@ sed -i 's|Icon=.*|Icon="$(INSTALL_PATH)/$(ASSET_PATH)/icon.png"|g' "$(DESTDIR)$(APPS_PATH)/flatcam-evo.desktop"
	cp -f "$(ASSET_PATH)/flatcam-mime.xml" "$(DESTDIR)$(MIME_PATH)/flatcam-evo.xml"
	install -m 644 flatcam-evo.1 "$(DESTDIR)$(MAN_PATH)/flatcam-evo.1"
	-update-mime-database "$(DESTDIR)/usr/share/mime"
	-update-desktop-database "$(DESTDIR)$(APPS_PATH)"
else
	@ echo "Installing locally for $(USER) only"
	mkdir -p "$(LOCAL_APPS_PATH)" "$(LOCAL_BIN_PATH)" "$(LOCAL_MIME_PATH)/packages" "$(LOCAL_MAN_PATH)"
	chmod +x "$(LOCAL_PATH)/$(ASSET_PATH)/flatcam-evo"
	ln -sf "$(LOCAL_PATH)/$(ASSET_PATH)/flatcam-evo" "$(LOCAL_BIN_PATH)/flatcam-evo"
	cp -f "$(ASSET_PATH)/flatcam-evo.desktop" "$(LOCAL_APPS_PATH)/flatcam-evo.desktop"
	@ sed -i 's|Exec=.*|Exec="$(LOCAL_PATH)/$(ASSET_PATH)/flatcam-evo" %F|g' "$(LOCAL_APPS_PATH)/flatcam-evo.desktop"
	@ sed -i 's|Icon=.*|Icon=$(LOCAL_PATH)/$(ASSET_PATH)/icon.png|g' "$(LOCAL_APPS_PATH)/flatcam-evo.desktop"
	cp -f "$(ASSET_PATH)/flatcam-mime.xml" "$(LOCAL_MIME_PATH)/packages/flatcam-evo.xml"
	install -m 644 flatcam-evo.1 "$(LOCAL_MAN_PATH)/flatcam-evo.1"
	-update-mime-database "$(LOCAL_MIME_PATH)"
	-update-desktop-database "$(LOCAL_APPS_PATH)"
endif

remove:
ifeq ($(USER_ID), 0)
	@ echo "Uninstalling it system-wide"
	rm -rf "$(INSTALL_PATH)"
	rm -f "$(BIN_PATH)/flatcam-evo"
	rm -f "$(APPS_PATH)/flatcam-evo.desktop"
	rm -f "$(MIME_PATH)/flatcam-evo.xml" "$(MAN_PATH)"/flatcam-evo.1*
	-update-mime-database /usr/share/mime
	-update-desktop-database "$(APPS_PATH)"
else
	@ echo "Uninstalling only for $(USER) user"
	rm -f "$(LOCAL_BIN_PATH)/flatcam-evo" "$(LOCAL_APPS_PATH)/flatcam-evo.desktop"
	rm -f "$(LOCAL_MIME_PATH)/packages/flatcam-evo.xml" "$(LOCAL_MAN_PATH)/flatcam-evo.1"
	-update-mime-database "$(LOCAL_MIME_PATH)"
	-update-desktop-database "$(LOCAL_APPS_PATH)"
endif
