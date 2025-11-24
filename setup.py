#!/usr/bin/env python3
import os
from setuptools import setup, find_packages

VERSION = 'v0.5.9'
PACKAGE_NAME = 'lcr-api-3'
HERE = os.path.abspath(os.path.dirname(__file__))
DOWNLOAD_URL = ('https://github.com/tovarj5/LCR-API-3/archive/'
                '{}.zip'.format(VERSION))

PACKAGES = find_packages(exclude=['tests', 'tests.*'])

REQUIRES = [
    'requests>=2,<3',
]

here = os.path.abspath(os.path.dirname(__file__))
with open(os.path.join(here, 'README.md'), encoding='utf-8') as f:
    long_description = f.read()

setup(
    name=PACKAGE_NAME,
    version=VERSION,
    license='MIT License',
    download_url=DOWNLOAD_URL,
    author='Spencer Smith',
    author_email='jacobltovar@gmail.com',
    description='An API for the LDS churches Leader and Clerk Resources (LCR),',
    long_description=long_description,
    long_description_content_type='text/markdown',
    url='https://github.com/tovarj5/LCR-API-3',
    packages=PACKAGES,
    include_package_data=True,
    zip_safe=False,
    platforms='any',
    install_requires=REQUIRES,
    test_suite='tests',
)
