#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/usb/IOUSBLib.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>

#ifndef kIOMainPortDefault
#define kIOMainPortDefault 0
#endif

#define APPLE_VENDOR_ID 0x05AC
#define PRODUCT_MIN 0x12A0
#define PRODUCT_MAX 0x12AF
#define PRODUCT_KNOWN 0x12A8

static int property_is_int(io_registry_entry_t entry, CFStringRef key, uint32_t *out) {
    CFTypeRef prop = IORegistryEntryCreateCFProperty(entry, key, kCFAllocatorDefault, 0);
    if (!prop) return 0;
    if (CFGetTypeID(prop) != CFNumberGetTypeID()) {
        CFRelease(prop);
        return 0;
    }
    int ok = CFNumberGetValue((CFNumberRef)prop, kCFNumberSInt32Type, (void *)out);
    CFRelease(prop);
    return ok;
}

static int find_iphone(mach_port_t mainPort, const char *className, io_service_t *outService) {
    CFDictionaryRef matching = IOServiceMatching(className);
    if (!matching) return 0;
    io_iterator_t iter = 0;
    kern_return_t kr = IOServiceGetMatchingServices(mainPort, matching, &iter);
    /* IOServiceMatching retains dictionary; matching is consumed. */
    if (kr != KERN_SUCCESS) return 0;
    io_service_t service;
    while ((service = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        uint32_t vendor = 0;
        uint32_t product = 0;
        int haveVendor = property_is_int(service, CFSTR("idVendor"), &vendor);
        int haveProduct = property_is_int(service, CFSTR("idProduct"), &product);
        if (haveVendor && haveProduct && vendor == APPLE_VENDOR_ID &&
            product >= PRODUCT_MIN && product <= PRODUCT_MAX) {
            IOObjectRelease(iter);
            *outService = service;
            return 1;
        }
        IOObjectRelease(service);
    }
    IOObjectRelease(iter);
    return 0;
}

static int send_request_with_fallback(IOUSBDeviceInterface300 **dev, IOUSBDevRequest *req,
                                      int *opened, int useOpenFallback) {
    IOReturn rc = (*dev)->DeviceRequest(dev, req);
    if (useOpenFallback && (rc == kIOReturnNotOpen || rc != kIOReturnSuccess)) {
        IOReturn openRc = (*dev)->USBDeviceOpen(dev);
        printf("USBDeviceOpen: 0x%08x\n", (unsigned int)openRc);
        if (openRc == kIOReturnSuccess) {
            *opened = 1;
        }
        req->wLenDone = 0;
        rc = (*dev)->DeviceRequest(dev, req);
    }
    return (int)rc;
}

int main(int argc, char **argv) {
    const char *mode = "--inspect";
    int setConfigValue = -1;
    if (argc >= 2) {
        if (strcmp(argv[1], "--inspect") == 0) {
            mode = "--inspect";
        } else if (strcmp(argv[1], "--switch") == 0) {
            mode = "--switch";
        } else if (strcmp(argv[1], "--set-config") == 0) {
            if (argc < 3) {
                fprintf(stderr, "Usage: %s --set-config <N> (1..255)\n", argv[0]);
                return 1;
            }
            char *end = NULL;
            long v = strtol(argv[2], &end, 10);
            if (!end || *end != '\0' || v < 1 || v > 255) {
                fprintf(stderr, "Invalid configuration value: %s\n", argv[2]);
                return 1;
            }
            setConfigValue = (int)v;
            mode = "--set-config";
        } else {
            fprintf(stderr, "Usage: %s [--inspect|--switch|--set-config <N>]\n", argv[0]);
            return 1;
        }
    }

    mach_port_t mainPort = kIOMainPortDefault;
    io_service_t service = IO_OBJECT_NULL;
    int found = find_iphone(mainPort, kIOUSBDeviceClassName, &service);
    if (!found) {
        found = find_iphone(mainPort, "IOUSBHostDevice", &service);
    }
    if (!found) {
        printf("No Apple iPhone USB device found (idVendor=0x%04x, idProduct=0x%04x..0x%04x)\n",
               APPLE_VENDOR_ID, PRODUCT_MIN, PRODUCT_MAX);
        return 1;
    }

    uint32_t vendor = 0;
    uint32_t product = 0;
    uint64_t locationID = 0;
    int haveVendor = property_is_int(service, CFSTR("idVendor"), &vendor);
    int haveProduct = property_is_int(service, CFSTR("idProduct"), &product);
    /* locationID may be 32-bit or 64-bit depending on SDK; read as SInt64 via CFNumber. */
    {
        CFTypeRef prop = IORegistryEntryCreateCFProperty(service, CFSTR("locationID"), kCFAllocatorDefault, 0);
        if (prop && CFGetTypeID(prop) == CFNumberGetTypeID()) {
            SInt64 v64 = 0;
            if (CFNumberGetValue((CFNumberRef)prop, kCFNumberSInt64Type, &v64)) {
                locationID = (uint64_t)v64;
            }
            CFRelease(prop);
        }
    }
    printf("Found iPhone: idVendor=0x%04x idProduct=0x%04x locationID=0x%llx\n",
           haveVendor ? vendor : 0u, haveProduct ? product : 0u,
           (unsigned long long)locationID);
    if (haveProduct && product == PRODUCT_KNOWN) {
        printf("idProduct matches 0x%04x\n", PRODUCT_KNOWN);
    }

    IOCFPlugInInterface **plugInInterface = NULL;
    IOUSBDeviceInterface300 **dev = NULL;
    SInt32 score = 0;
    IOReturn rc = IOCreatePlugInInterfaceForService(service, kIOUSBDeviceUserClientTypeID,
                                                    kIOCFPlugInInterfaceID, &plugInInterface, &score);
    if (rc != kIOReturnSuccess || !plugInInterface) {
        printf("IOCreatePlugInInterfaceForService: 0x%08x\n", (unsigned int)rc);
        IOObjectRelease(service);
        return 1;
    }

    IOReturn plugRc = (*plugInInterface)->QueryInterface(plugInInterface,
        CFUUIDGetUUIDBytes(kIOUSBDeviceInterfaceID300), (void **)&dev);
    if (plugRc != kIOReturnSuccess || !dev) {
        printf("QueryInterface kIOUSBDeviceInterfaceID300: 0x%08x\n", (unsigned int)plugRc);
        (*plugInInterface)->Release(plugInInterface);
        IOObjectRelease(service);
        return 1;
    }

    int opened = 0;
    int result = 0;

    if (strcmp(mode, "--inspect") == 0) {
        UInt8 curConfig = 0;
        IOReturn cfgRc = (*dev)->GetConfiguration(dev, &curConfig);
        printf("GetConfiguration: 0x%08x bConfigurationValue=%u\n",
               (unsigned int)cfgRc, (unsigned int)curConfig);

        UInt8 numConfigs = 0;
        IOReturn numRc = (*dev)->GetNumberOfConfigurations(dev, &numConfigs);
        printf("GetNumberOfConfigurations: 0x%08x numConfigs=%u\n",
               (unsigned int)numRc, (unsigned int)numConfigs);

        for (UInt32 i = 0; numRc == kIOReturnSuccess && i < numConfigs; i++) {
            IOUSBConfigurationDescriptor *configDesc = NULL;
            IOReturn descRc = (*dev)->GetConfigurationDescriptorPtr(dev, i, &configDesc);
            printf("GetConfigurationDescriptorPtr[%u]: 0x%08x\n", (unsigned int)i, (unsigned int)descRc);
            if (descRc != kIOReturnSuccess || !configDesc) continue;
            printf("  bConfigurationValue=%u wTotalLength=%u bNumInterfaces=%u\n",
                   (unsigned int)configDesc->bConfigurationValue,
                   (unsigned int)OSSwapLittleToHostInt16(configDesc->wTotalLength),
                   (unsigned int)configDesc->bNumInterfaces);

            uint16_t totalLen = OSSwapLittleToHostInt16(configDesc->wTotalLength);
            const UInt8 *bytes = (const UInt8 *)configDesc;
            size_t offset = configDesc->bLength;
            while (offset < totalLen) {
                UInt8 dlen = bytes[offset];
                if (dlen < 2 || offset + dlen > totalLen) break;
                UInt8 dtype = bytes[offset + 1];
                if (dtype == 4 && dlen >= 9) {
                    printf("  Interface: bInterfaceNumber=%u bAlternateSetting=%u bNumEndpoints=%u bInterfaceClass=%u bInterfaceSubClass=%u bInterfaceProtocol=%u\n",
                           (unsigned int)bytes[offset + 2],
                           (unsigned int)bytes[offset + 3],
                           (unsigned int)bytes[offset + 4],
                           (unsigned int)bytes[offset + 5],
                           (unsigned int)bytes[offset + 6],
                           (unsigned int)bytes[offset + 7]);
                }
                offset += dlen;
            }
        }

        UInt8 modeBuf[4] = {0, 0, 0, 0};
        IOUSBDevRequest req;
        memset(&req, 0, sizeof(req));
        req.bmRequestType = 0xC0;
        req.bRequest = 0x45;
        req.wValue = 0;
        req.wIndex = 0;
        req.wLength = 4;
        req.pData = modeBuf;
        int reqRc = send_request_with_fallback(dev, &req, &opened, 1);
        printf("GET_USB_MODE_REQUEST: 0x%08x wLenDone=%u data=%u:%u:%u:%u\n",
               (unsigned int)reqRc, (unsigned int)req.wLenDone,
               (unsigned int)modeBuf[0], (unsigned int)modeBuf[1],
               (unsigned int)modeBuf[2], (unsigned int)modeBuf[3]);
    } else if (strcmp(mode, "--switch") == 0) {
        UInt8 respBuf = 0;
        IOUSBDevRequest req;
        memset(&req, 0, sizeof(req));
        req.bmRequestType = 0xC0;
        req.bRequest = 0x52;
        req.wValue = 0x0000;
        req.wIndex = 0x0004;
        req.wLength = 1;
        req.pData = &respBuf;
        int reqRc = send_request_with_fallback(dev, &req, &opened, 1);
        printf("CarPlay Vendor Request: 0x%08x wLenDone=%u resp=0x%02x\n",
               (unsigned int)reqRc, (unsigned int)req.wLenDone, (unsigned int)respBuf);
    } else if (strcmp(mode, "--set-config") == 0) {
        IOReturn openRc = (*dev)->USBDeviceOpen(dev);
        printf("USBDeviceOpen: 0x%08x\n", (unsigned int)openRc);
        if (openRc == kIOReturnSuccess) opened = 1;
        IOReturn setRc = (*dev)->SetConfiguration(dev, (UInt8)setConfigValue);
        printf("SetConfiguration(%d): 0x%08x\n", setConfigValue, (unsigned int)setRc);
        result = (setRc == kIOReturnSuccess) ? 0 : 1;
    }

    printf("Device opened: %s\n", opened ? "yes" : "no");
    if (opened) {
        IOReturn closeRc = (*dev)->USBDeviceClose(dev);
        printf("USBDeviceClose: 0x%08x\n", (unsigned int)closeRc);
    }
    (*dev)->Release(dev);
    (*plugInInterface)->Release(plugInInterface);
    IOObjectRelease(service);
    return result;
}
