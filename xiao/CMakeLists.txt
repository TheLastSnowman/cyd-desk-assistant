# Firmware for the XIAO ESP32-S3 Sense in Volt's forehead: "Hey Volt" voice prompts.
# Build with ESP-IDF 5.5 (see xiao/README.md):  idf.py build flash monitor
cmake_minimum_required(VERSION 3.16)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(volt_xiao)
