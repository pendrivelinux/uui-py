Universal USB Installer (C) https://pendrivelinux.com (covered under GNU GPL License) - see UUI-Copying

==================== Background of Universal USB Installer: ====================

Universal USB Installer is an easy to use Multiboot script created using NSIS. Universal USB Installer's purpose is to help automate the creation of a bootable USB flash drive that can be used to boot multiple Linux based distributions (one at a time).
The end result should be a bootable USB flash drive that will get you up and running with your chosen Live Distributions, all without having to do the research and perform the steps by hand. 


==================== How Universal USB Installer (UUI) works:====================

Universal USB Installer currently uses the offical builds of Ventoy/Ventoy2Disk https://github.com/ventoy/Ventoy to make the chosen USB drive bootable for UEFI and Legacy BIOS booting. 
You can use Universal USB Installer to find new distributions and tools to add to your USB device and learn more about or download related ISO files through links provided within the tool.
ISO files are organized by type and copied to the Universal USB Installer folder and categorized subdirectories on the USB device. 
For example; Linux-ISOS, System-Tools, Windows-Installers, Antivirus-Tools, etc. 
Persistence files can be created for each Ubuntu based distribution and are stored alongside their cooresponding ISOs.

Once a drive has been prepared, you can also opt to simply drag and drop ISO files anywhere inside of the Multiboot folder or directories within (without using Universal USB Installer).


==================== Universal USB Installer Key Features: ====================

+ Official Website links are provided to help you learn more about each USB bootable distribution.
+ Download links make it easy to find new ISO files to try on your bootable USB.
+ Up to 40GB persistence file creation for Arch, Fedora, Ubuntu and Debian based distributions such as KALI Linux.
+ Easily add or remove installed ISO distributions and persistent block files.
+ Automatic drive preparation using a Fat32 boot partition and exFAT partition for storage.
+ Optional ability to "Drag and Drop ISO files" onto USB.
+ 100% Free and Open Source (version specific source code is provided upon release).


Additional instructions and information for Universal USB Installer exFAT can be found HERE: https://pendrivelinux.com/universal-usb-installer-easy-as-1-2-3/

==================== Updating Ventoy (for builders): ====================

UUI uses Ventoy's official, unmodified release files. To update, put the new official ventoy-<version>-linux.tar.gz in UUI4Linux\ and the new ventoy-<version>-windows.zip in UUI4Windows\tools\, delete the old ones, and rebuild. The newest version is picked automatically.
