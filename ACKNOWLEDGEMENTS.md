# Acknowledgements

This engine was built on the work of other people. Credit is given here for what it runs on and for ideas that shaped it. A credit means "inspired by" or "built on"; it is not an endorsement by them, and none of them has reviewed this repository.

## Built on

- [SignalK server](https://github.com/SignalK/signalk-server) (Apache-2.0): the data layer the engine reads boat signals from.
- [canboat](https://github.com/canboat/canboat) and [canboatjs](https://github.com/canboat/canboatjs): the open NMEA 2000 message definitions behind the decoding that feeds SignalK.

No code from these projects is copied into this repository.

## Inspired by

- **WindSloth** by antmail123, a boat automation system built on these shared repositories (a private project, so there is no link). Three of its ideas shaped this engine: alert delivery that survives a restart and uses a second push channel, thresholds kept in a database instead of in the rule files, and monitoring thresholds such as the shoaling rate. Ideas only: the code here was written for this project.

Other credits are added with a link and licence when an idea from another project changes our design. Code from another project is used only after its licence has been read and the code reviewed.

## Reporting a missing credit

If your work shaped this design and is not listed, open an issue and say which part.
